"""Review C2 (2026-12-06): a failed create never leaves a half project in the list.

``set_protection`` ran after the project was registered and OUTSIDE the rollback that covers ``apply_plan``: when it
raised, the project stayed registered with a manifest and no template files - GET answered 200, the audit said
``project.created outcome=error``, and the next create of that id answered 409 ``id_taken``. ``_sync_mcp`` ran there
too, after a complete create, and turned it into an error. Driven through ``projects_service.create_project`` (the
function the POST /projects route calls), with the real registry in a sandboxed CORVIN_HOME (BundleBase).
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_project_bundle import BundleBase  # noqa: E402

from core.projects import registry  # noqa: E402


class HalfProject(BundleBase):
    def _plan(self, title: str):
        target = self.tmp / "projects" / title.lower()
        return self.svc.plan_project("_default", template="plain", title=title, location=str(target)), target

    def test_a_refused_protection_write_takes_the_project_off_the_list(self):
        plan, _ = self._plan("Guarded")
        with mock.patch.object(registry, "set_protection", side_effect=registry.RegistryError("invalid protection")):
            with self.assertRaises(self.svc.Conflict) as cm:
                self.svc.create_project("_default", plan["plan_id"])
        self.assertEqual(cm.exception.reason_class, "create_failed")
        self.assertIsNone(registry.get("_default", plan["project_id"]), "a half project stayed in the list")

    def test_a_failed_mcp_record_does_not_turn_a_complete_project_into_an_error(self):
        plan, _ = self._plan("Mcpless")
        with mock.patch.object(self.svc, "_sync_mcp", side_effect=RuntimeError("registry lock busy")):
            out = self.svc.create_project("_default", plan["plan_id"])
        self.assertEqual(out["project"]["id"], plan["project_id"])
        self.assertIsNotNone(registry.get("_default", plan["project_id"]))
