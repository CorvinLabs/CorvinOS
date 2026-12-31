"""E2E: Child Safety is installed and enabled by boot; the HTTP surface enforces the parent password, the
schedule/lock/grant flow works, and the protected person in the same session cannot change the policy.

Needs the plugin source (CORVIN_MARKETPLACE_ROOT or a sibling Corvin-Marketplace checkout).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402

_ID = "plugin:buildin-security_compliance-child_safety"
_BASE = "/v1/console/child-safety"
_PW = "Sommer-2026!"


class ChildSafetyEndToEnd(unittest.TestCase):
    def setUp(self):
        from corvin_console import default_plugins
        from corvin_console.routes import marketplace_resolve

        try:
            marketplace_resolve.resolve_builtin_dir(_ID)
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Child Safety plugin source not reachable: {exc}")
        self.dp = default_plugins
        self.tmp = Path(tempfile.mkdtemp(prefix="child-safety-boot-"))

    def test_full_parent_flow(self):
        entries = [e for e in self.dp.load_list() if e["index_id"] == _ID]
        self.assertEqual(len(entries), 1)
        with _sandbox(self.tmp) as (client, csrf, home, _):
            h = {"X-CSRF-Token": csrf}
            r0 = client.get(f"{_BASE}/status"); self.assertEqual(r0.status_code, 404, f"absent before install: {r0.text}")

            result = self.dp.provision("_default", entries=entries)[0]
            self.assertEqual((result["status"], result.get("enabled")), ("installed", True), result)
            panels = client.get("/v1/console/capabilities/manifest").json()["panels"]
            self.assertEqual([p["element"]["component"] for p in panels if p["route"].strip("/") == "child-safety"],
                             ["ChildSafetyPage"])

            st = client.get(f"{_BASE}/status").json()
            self.assertFalse(st["configured"])
            self.assertTrue(st["access"]["allowed"])

            # mutations need CSRF
            self.assertIn(client.post(f"{_BASE}/setup", json={"password": _PW, "profile": "child_6_9"}).status_code,
                          (401, 403))
            self.assertEqual(client.post(f"{_BASE}/setup", headers=h, json={"password": "short", "profile": "novice"})
                             .status_code, 400)
            setup = client.post(f"{_BASE}/setup", headers=h, json={"password": _PW, "profile": "child_6_9"})
            self.assertEqual(setup.status_code, 200, setup.text)
            body = setup.json()
            token, recovery = body["parent_token"], body["recovery_code"]
            self.assertTrue(token and recovery)
            self.assertEqual(client.post(f"{_BASE}/setup", headers=h, json={"password": _PW, "profile": "novice"})
                             .status_code, 400, "setup only once")

            # --- the protected person: same session + CSRF, no parent token ---------------------------
            self.assertEqual(client.put(f"{_BASE}/config", headers=h, json={"enabled": False}).status_code, 401)
            self.assertEqual(client.post(f"{_BASE}/access", headers=h, json={"action": "unlock", "minutes": 60})
                             .status_code, 401)
            self.assertEqual(client.get(f"{_BASE}/requests").status_code, 401)
            self.assertEqual(client.post(f"{_BASE}/access", headers={**h, "X-Parent-Token": "guess"},
                                         json={"action": "clear"}).status_code, 401)
            pub = client.get(f"{_BASE}/status").json()
            self.assertNotIn("password", str(pub))
            self.assertNotIn("recovery", str(pub))

            # --- the parent ------------------------------------------------------------------------------
            P = {**h, "X-Parent-Token": token}
            self.assertTrue(client.get(f"{_BASE}/session", headers={"X-Parent-Token": token}).json()["parent"])
            cfg = client.put(f"{_BASE}/config", headers=P, json={
                "timezone": "UTC", "schedule": {"mon": [["15:00", "18:00"]], "sat": [["09:00", "12:00"]]}})
            self.assertEqual(cfg.status_code, 200, cfg.text)
            self.assertEqual(client.put(f"{_BASE}/config", headers=P,
                                        json={"schedule": {"mon": [["18:00", "15:00"]]}}).status_code, 400)
            locked = client.post(f"{_BASE}/access", headers=P, json={"action": "lock"}).json()
            self.assertEqual(locked["access"]["reason"], "parent_locked")
            freed = client.post(f"{_BASE}/access", headers=P, json={"action": "unlock", "minutes": 30}).json()
            self.assertEqual(freed["access"]["reason"], "parent_unlocked")
            self.assertEqual(client.post(f"{_BASE}/access", headers=P, json={"action": "unlock"}).status_code, 400)

            # a blocked item reaches the parent and is released for a while
            from core.child_safety import state
            state.add_request("_default", "tool_class", "web", "TC-web", "child_6_9")
            reqs = client.get(f"{_BASE}/requests", headers=P).json()
            self.assertEqual([(r["kind"], r["target"]) for r in reqs["requests"]], [("tool_class", "web")])
            ok = client.post(f"{_BASE}/requests/{reqs['requests'][0]['id']}/approve", headers=P, json={"minutes": 20})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(len(ok.json()["grants"]), 1)
            self.assertEqual(client.post(f"{_BASE}/requests/nope/approve", headers=P, json={"minutes": 5}).status_code,
                             400)

            # --- T-0005: only the parent reads or sets notification settings; the address never leaves them ---
            self.assertEqual(client.get(f"{_BASE}/notify").status_code, 401)
            self.assertEqual(client.put(f"{_BASE}/notify", headers=h, json={"enabled": True}).status_code, 401)
            self.assertEqual(client.get(f"{_BASE}/incidents").status_code, 401)
            self.assertEqual(client.put(f"{_BASE}/notify", headers=P, json={
                "enabled": True, "channel": "email", "address": "nope"}).status_code, 400)
            nt = client.put(f"{_BASE}/notify", headers=P, json={
                "enabled": True, "contact_name": "Oma", "channel": "email", "address": "oma@example.org",
                "detail": "details"})
            self.assertEqual(nt.status_code, 200, nt.text)
            self.assertEqual(nt.json()["delivery"], "not_connected")
            self.assertNotIn("oma@example.org", str(client.get(f"{_BASE}/status").json()), "not in the public status")
            self.assertEqual(client.get(f"{_BASE}/channels").status_code, 401)
            chans = client.get(f"{_BASE}/channels", headers=P).json()["channels"]
            self.assertIn("email", [c["channel"] for c in chans])
            self.assertTrue(all(c["connected"] is False for c in chans), "a fresh install has no bridge connected")
            state.add_incident("_default", "prompt", "self_harm", "SH1", "child_6_9")
            inc = client.get(f"{_BASE}/incidents", headers=P).json()
            self.assertEqual([(i["target"], i["reason"]) for i in inc["incidents"]], [("self_harm", "self_harm")])

            # --- T-0004: children with their own PIN; the PIN decides who the system treats as present ---------
            self.assertEqual(client.get(f"{_BASE}/children").status_code, 401)
            self.assertEqual(client.post(f"{_BASE}/children", headers=h, json={"name": "Mia", "profile": "child_6_9"}).status_code, 401)
            mia = client.post(f"{_BASE}/children", headers=P, json={"name": "Mia", "profile": "child_6_9"})
            self.assertEqual(mia.status_code, 200, mia.text)
            mia = mia.json()
            self.assertRegex(mia["pin"], r"^\d{4}$")
            self.assertNotIn(mia["pin"], str(client.get(f"{_BASE}/children", headers=P).json()), "PIN only on demand")
            self.assertNotIn(mia["pin"], str(client.get(f"{_BASE}/status").json()))
            self.assertEqual(client.post(f"{_BASE}/children/{mia['id']}/pin/reveal", headers=h).status_code, 401)
            self.assertEqual(client.post(f"{_BASE}/children/{mia['id']}/pin/reveal", headers=P).json()["pin"], mia["pin"])
            self.assertEqual(client.post(f"{_BASE}/child/enter", headers=h, json={"pin": "00000"}).status_code, 400)
            entered = client.post(f"{_BASE}/child/enter", headers=h, json={"pin": mia["pin"]})
            self.assertEqual(entered.status_code, 200, entered.text)
            self.assertEqual(entered.json()["active_child"]["name"], "Mia")
            self.assertEqual(client.post(f"{_BASE}/child/leave", headers=h).json()["active_child"], None)

            # --- wrong passwords back off, right one still works after the wait is simulated away ---------------
            for _ in range(5):
                bad = client.post(f"{_BASE}/login", headers=h, json={"password": "wrong-password"})
                self.assertEqual(bad.status_code, 400)
            self.assertIn("try again", client.post(f"{_BASE}/login", headers=h, json={"password": _PW}).text)
            self.assertGreater(client.get(f"{_BASE}/status").json()["login_locked_s"], 0)

            # --- password change signs the parent out; recovery code brings them back ---------------------------
            from core.child_safety import service
            state.mutate("_default", lambda s: s["failures"].update({"count": 0, "locked_until": 0}))
            P2 = {**h, "X-Parent-Token": client.post(f"{_BASE}/login", headers=h, json={"password": _PW}).json()["parent_token"]}
            self.assertEqual(client.post(f"{_BASE}/password", headers=P2,
                                         json={"old_password": _PW, "new_password": "Herbst-2027?!"}).status_code, 200)
            self.assertEqual(client.get(f"{_BASE}/requests", headers=P2).status_code, 401, "tokens revoked")
            rec = client.post(f"{_BASE}/recover", headers=h, json={"recovery_code": recovery, "new_password": "Winter-2028?!"})
            self.assertEqual(rec.status_code, 200, rec.text)
            self.assertNotEqual(rec.json()["recovery_code"], recovery)

            # --- disabling protection needs the parent and is audited -----------------------------------------
            P3 = {**h, "X-Parent-Token": rec.json()["parent_token"]}
            off = client.put(f"{_BASE}/config", headers=P3, json={"enabled": False})
            self.assertEqual(off.status_code, 200, off.text)
            self.assertEqual(off.json()["access"]["reason"], "protection_off")
            chain = (home / "tenants" / "_default" / "global" / "forge" / "audit.jsonl")
            log = chain.read_text(encoding="utf-8") if chain.is_file() else ""
            for ev in ("childsafety.setup", "childsafety.auth_failed", "childsafety.auth_lockout",
                       "childsafety.grant_created", "childsafety.password_changed",
                       "childsafety.recovery_used", "childsafety.disabled"):
                self.assertIn(ev, log, ev)
            for secret in (_PW, "Herbst-2027?!", "Winter-2028?!", recovery, token):
                self.assertNotIn(secret, log)


if __name__ == "__main__":
    unittest.main()
