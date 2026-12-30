import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import guardian_core as core
from extension_api import ExtensionHook, HookResult


class GuardianResponse(ExtensionHook):
    priority = 100

    def handle(self, tool_name, tool_input, ctx):
        msg = core.gate(ctx, "response", str((tool_input or {}).get("text", "")), tool_input)
        return HookResult.deny(msg) if msg else HookResult.allow()
