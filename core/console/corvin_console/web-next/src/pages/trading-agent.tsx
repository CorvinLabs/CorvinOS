/**
 * Trading Agent — console panel for the private `trading_agent` marketplace plugin
 * (CorvinOS-Apps, contributor tier, origin=community).
 *
 * The plugin is NOT console-native code: it is its own long-running server
 * (`trading-agent-panel.service`, `python -m trading_agent serve`, loopback-only,
 * TradingView Lightweight Charts + a tabbed app — Strategy, Chart, Agent, Dashboard,
 * Decoder, Live experiments, Knowledge, Learning, Agents, Agent view, Account,
 * Trades, Backtests, Sentiment, Risk, Setup, Settings; see the plugin's own
 * docs/PANEL_TABS.md). This page is a thin console-native mount point: it embeds
 * that already-working SPA in a sandboxed iframe via the SAME PanelHost + sandbox
 * discipline every external/community panel on this console uses (ADR-0362 P4) —
 * "allow-scripts" ONLY, never "allow-same-origin" (that would hand the frame the
 * operator's console session).
 *
 * This is deliberately NOT the generic ADR-2189 `/capabilities/surfaces` web_surface
 * loader (still PROPOSED, unbuilt) — it is a plugin-declared console_panel
 * (ADR-0455/ADR-0561), exactly like VideoProducerPage / CorvinKnowledgePage: the
 * plugin's registry record names this component (`console_panel.component`), and
 * PluginLifecycle.enable/disable (corvin_plugins/state.py::_sync_console_panel)
 * reflects that into the sidebar — no console rebuild for install/uninstall.
 *
 * The sandboxed frame has an opaque ("null") origin — by design, so it can never
 * reach the operator's console session. The plugin's OWN server (`panel/auth.py`)
 * refuses every cross-origin request unless it carries a `?t=<token>` matching its
 * `panel.token` file. That token is not baked into this bundle (it would then be
 * public and the plugin's own "only the console-served sidebar page knows it"
 * guarantee would be false) — the console reads it server-side, on behalf of this
 * session, from `GET /v1/console/trading-agent/panel-token`, and only then sets
 * the iframe `src`. Until that resolves there is nothing safe to embed yet.
 */
import { useEffect, useState } from "react";
import PanelHost, { PANEL_SANDBOX } from "@/panels/PanelHost";
import { api, ApiError } from "@/lib/api";

/** Loopback-only; the plugin's own systemd user service
 * (`trading-agent-panel.service`, scripts/install_panel_service.sh in the plugin
 * repo). Fixed and author-controlled — not a value the backend or another tenant
 * can redirect — so it is used directly, unlike the backend-supplied `src` a
 * manifest "iframe" panel gets (which goes through `safePanelSrc`). */
const TRADING_AGENT_PANEL_BASE = "http://127.0.0.1:8780/";

export function TradingAgentPage() {
  const [src, setSrc] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    api<{ token: string }>("/trading-agent/panel-token")
      .then((r) => {
        if (live) setSrc(`${TRADING_AGENT_PANEL_BASE}?t=${encodeURIComponent(r.token)}`);
      })
      .catch((e: unknown) => {
        if (live) setError(e instanceof ApiError ? e.message : "The panel token could not be read.");
      });
    return () => { live = false; };
  }, []);

  if (error) {
    return <p role="alert" className="p-4 text-sm text-destructive" data-testid="trading-agent-error">{error}</p>;
  }
  if (!src) {
    return <p className="p-4 text-sm text-muted-foreground">Loading…</p>;
  }
  return (
    <div className="flex h-full flex-col">
      <PanelHost src={src} sandbox={PANEL_SANDBOX} />
    </div>
  );
}

export default TradingAgentPage;
