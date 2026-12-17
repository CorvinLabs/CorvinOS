"""Code anchors stage (Corvin-Knowledge ADR-2355, T-0617): the knowledge the line index binds to the code locations a task names.

Pure (reads files, starts nothing, sends nothing), so it runs pre-gate like `graph`; what it adds is part of the brief Gate-1/Gate-2 see.
`requires=("memory",)` - memory builds the brief it writes into. A task that names no code location costs one regex and adds nothing.
"""
from __future__ import annotations

from .base import StageTelemetry
from .registry import register_stage


class CodeAnchorsStage:
    id = "code_anchors"
    requires: tuple = ("memory",)
    effect = "pure"
    trust = "builtin"

    def run(self, bundle, ctx):
        from ..code_anchor_context import bound_knowledge  # noqa: PLC0415
        items = bound_knowledge(bundle.task, ctx.tenant_id)
        if bundle.brief is not None:
            bundle.brief.code_anchors = items
        bundle.scratch["code_anchors"] = items
        tel = StageTelemetry(
            stage="code_anchors", status="ok" if items else "empty",
            sources=[{"id": e["id"], "location": it["location"]} for it in items for e in it["entries"]][:12])
        return bundle, tel


register_stage(CodeAnchorsStage())
