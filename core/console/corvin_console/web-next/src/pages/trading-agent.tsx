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
 */
import PanelHost, { PANEL_SANDBOX } from "@/panels/PanelHost";

/** Loopback-only; the plugin's own systemd user service
 * (`trading-agent-panel.service`, scripts/install_panel_service.sh in the plugin
 * repo). Fixed and author-controlled — not a value the backend or another tenant
 * can redirect — so it is used directly, unlike the backend-supplied `src` a
 * manifest "iframe" panel gets (which goes through `safePanelSrc`). */
const TRADING_AGENT_PANEL_URL = "http://127.0.0.1:8780/";

export function TradingAgentPage() {
  return (
    <div className="flex h-full flex-col">
      <PanelHost src={TRADING_AGENT_PANEL_URL} sandbox={PANEL_SANDBOX} />
    </div>
  );
}

export default TradingAgentPage;
