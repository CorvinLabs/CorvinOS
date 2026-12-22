"""E2E (real HTTP + WS, through the actual FastAPI router): the canvas panel
backend (ADR-2371 / CONCEPT-0154, NOTE-0028 Phase 2).

Proves, over the wire (not by calling route functions directly):
* create -> list -> get a canvas through the real router + session auth;
* a user op commits and bumps the version;
* a stale ``base_version`` is rejected with 409, not silently applied;
* a WS viewer of the canvas receives the live broadcast of an op committed
  via the REST endpoint — the "both actors draw on the same document and see
  each other's strokes" claim, proven against the real transport boundary.

Reuses the ``_sandbox`` TestClient pattern (CORVIN_HOME sandbox + a real
authenticated session cookie) already established by
``test_admin_route.py`` / ``test_kb_tenant_board_e2e.py``.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_route import _sandbox  # noqa: E402


class CanvasRoutesE2E(unittest.TestCase):
    def test_create_list_get_and_op_roundtrip_over_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _sandbox(Path(tmp)) as (client, _csrf, _home, _clients):
                created = client.post(
                    "/v1/console/canvas/sets/chat/chat-e2e-1", json={"title": "My drawing"},
                )
                self.assertEqual(created.status_code, 200, created.text)
                canvas = created.json()
                self.assertEqual(canvas["version"], 0)
                canvas_id = canvas["canvas_id"]

                listed = client.get("/v1/console/canvas/sets/chat/chat-e2e-1")
                self.assertEqual(listed.status_code, 200)
                self.assertEqual([c["canvas_id"] for c in listed.json()["canvases"]], [canvas_id])

                fetched = client.get(f"/v1/console/canvas/chat/chat-e2e-1/{canvas_id}")
                self.assertEqual(fetched.status_code, 200)
                self.assertEqual(fetched.json()["canvas_id"], canvas_id)

                op_resp = client.post(
                    f"/v1/console/canvas/chat/chat-e2e-1/{canvas_id}/ops",
                    json={
                        "op": "add_text_layer",
                        "layer": {
                            "layer_id": "l1", "type": "text", "created_at": 0.0,
                            "text": "hello", "x": 1.0, "y": 2.0,
                        },
                        "base_version": 0,
                    },
                )
                self.assertEqual(op_resp.status_code, 200, op_resp.text)
                updated = op_resp.json()
                self.assertEqual(updated["version"], 1)
                self.assertEqual(len(updated["layers"]), 1)
                self.assertEqual(updated["layers"][0]["added_by"], "user")

                stale_resp = client.post(
                    f"/v1/console/canvas/chat/chat-e2e-1/{canvas_id}/ops",
                    json={
                        "op": "add_text_layer",
                        "layer": {
                            "layer_id": "l2", "type": "text", "created_at": 0.0,
                            "text": "late", "x": 0.0, "y": 0.0,
                        },
                        "base_version": 0,
                    },
                )
                self.assertEqual(stale_resp.status_code, 409)
                self.assertEqual(stale_resp.json()["detail"]["reason"], "stale_version")

                deleted = client.delete(f"/v1/console/canvas/chat/chat-e2e-1/{canvas_id}")
                self.assertEqual(deleted.status_code, 200)
                self.assertEqual(client.get(f"/v1/console/canvas/chat/chat-e2e-1/{canvas_id}").status_code, 404)

    def test_agent_inbox_path_is_projected_so_the_ide_plugin_never_composes_it(self):
        """The side-chat agent-collaboration flow needs to hand the agent an exact
        ``agent_ops_inbox.jsonl`` path for `assistant.canvas_draw`/`assistant.canvas_import_image`
        - the JS extension host must never hand-compose a tenant path (CLAUDE.md). The canvas
        response now carries it, derived through `canvas_agent_inbox.inbox_path_for`, the one
        place that already resolves it correctly."""
        with tempfile.TemporaryDirectory() as tmp:
            with _sandbox(Path(tmp)) as (client, _csrf, _home, _clients):
                created = client.post(
                    "/v1/console/canvas/sets/chat/chat-e2e-3", json={"title": "Agent-aware"},
                )
                self.assertEqual(created.status_code, 200, created.text)
                canvas = created.json()
                canvas_id = canvas["canvas_id"]
                self.assertIn("agent_inbox_path", canvas)
                self.assertTrue(canvas["agent_inbox_path"].endswith(f"{canvas_id}/agent_ops_inbox.jsonl"))

                fetched = client.get(f"/v1/console/canvas/chat/chat-e2e-3/{canvas_id}")
                self.assertEqual(fetched.json()["agent_inbox_path"], canvas["agent_inbox_path"])

                listed = client.get("/v1/console/canvas/sets/chat/chat-e2e-3")
                self.assertEqual(listed.json()["canvases"][0]["agent_inbox_path"], canvas["agent_inbox_path"])

    def test_ws_viewer_sees_the_live_broadcast_of_an_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _sandbox(Path(tmp)) as (client, _csrf, _home, _clients):
                created = client.post(
                    "/v1/console/canvas/sets/chat/chat-e2e-2", json={"title": "Shared"},
                )
                canvas_id = created.json()["canvas_id"]

                with client.websocket_connect(
                    f"/v1/console/canvas/chat/chat-e2e-2/{canvas_id}/stream"
                ) as ws:
                    ready = ws.receive_json()
                    self.assertEqual(ready["type"], "ready")

                    op_resp = client.post(
                        f"/v1/console/canvas/chat/chat-e2e-2/{canvas_id}/ops",
                        json={
                            "op": "add_image_layer",
                            "layer": {
                                "layer_id": "img1", "type": "image", "created_at": 0.0,
                                "asset_ref": "asset-xyz", "x": 0.0, "y": 0.0, "w": 50.0, "h": 50.0,
                            },
                            "base_version": 0,
                        },
                    )
                    self.assertEqual(op_resp.status_code, 200, op_resp.text)

                    broadcast = ws.receive_json()
                    self.assertEqual(broadcast["type"], "op")
                    self.assertEqual(broadcast["op"], "add_image_layer")
                    self.assertEqual(broadcast["added_by"], "user")
                    self.assertEqual(broadcast["version"], 1)
                    self.assertEqual(broadcast["layer"]["asset_ref"], "asset-xyz")


if __name__ == "__main__":
    unittest.main()
