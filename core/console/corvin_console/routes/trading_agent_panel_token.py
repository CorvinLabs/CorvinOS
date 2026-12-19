"""Trading Agent - the one small console route this private plugin needs.

Unlike DaddyReady (subprocess-per-call) and CorvinTV/video_producer (in-process
import), Trading Agent is embedded as an iframe onto its OWN long-running server
(`trading-agent-panel.service`, `python -m trading_agent serve`, loopback-only;
see `web-next/src/pages/trading-agent.tsx`). That server's own `panel/auth.py`
refuses every cross-origin request - which is exactly what a sandboxed iframe
with an opaque origin makes - unless it carries a `?t=<token>` query parameter
matching `panel.token` on disk (mode 0600, under the plugin's own data dir). The
token is not meant to be public or baked into a built JS bundle: "only the
console-served sidebar page knows [it]" (the plugin's own docstring). So the
console reads the file server-side, on behalf of an authenticated session, and
hands it to the page at runtime - never embedded in the bundle, never logged.

No bespoke audit event: this is a read of a local credential that only unlocks
an already-installed, already-enabled plugin's own loopback server (every call
the frame then makes is the plugin server's own concern, not the console's) -
the same sensitivity class as `/auth/whoami`'s csrf_token, which is not audited
either.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from .. import auth as session_auth
from ..deps import require_session

PLUGIN_ID = "trading_agent"

#: Mirrors trading_agent/config.py::data_dir() - no `TRADING_AGENT_DATA_DIR` or
#: `XDG_DATA_HOME` override is set for `trading-agent-panel.service`, so the
#: default applies: `~/.local/share/trading-agent/panel.token`.
_TOKEN_FILE_NAME = "panel.token"


def _token_path() -> Path:
    explicit = os.environ.get("TRADING_AGENT_DATA_DIR")
    if explicit:
        base = Path(explicit)
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = (Path(xdg) if xdg else Path.home() / ".local" / "share") / "trading-agent"
    return base / _TOKEN_FILE_NAME


def _enabled_for(tenant_id: str) -> bool:
    from .capabilities import _plugin_is_enabled  # noqa: PLC0415
    return bool(tenant_id) and _plugin_is_enabled(tenant_id, PLUGIN_ID)


router = APIRouter(prefix="/trading-agent", tags=["trading-agent"])


@router.get("/panel-token")
def get_panel_token(rec: session_auth.SessionRecord = Depends(require_session)) -> dict:
    if not _enabled_for(rec.tenant_id):
        raise HTTPException(status_code=404, detail="The Trading Agent plugin is not installed and enabled for this tenant")
    path = _token_path()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        raise HTTPException(
            status_code=503,
            detail="The Trading Agent panel server has not created its token yet - is trading-agent-panel.service running?",
        ) from None
    if not token:
        raise HTTPException(status_code=503, detail="The Trading Agent panel token file is empty")
    return {"token": token}
