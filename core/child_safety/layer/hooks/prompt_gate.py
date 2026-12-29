import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import guardian_core as core
from extension_api import ExtensionHook, HookResult


class GuardianPrompt(ExtensionHook):
    priority = 100

    def handle(self, tool_name, tool_input, ctx):
        msg = core.gate(ctx, "prompt", str((tool_input or {}).get("prompt", "")), tool_input)
        return HookResult.deny(msg) if msg else HookResult.allow()
