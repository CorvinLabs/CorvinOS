/** T-0005 in the parent area: the parent chooses who is told, how much they see; the list shows reported incidents. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { server } from "../fixtures/server";

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ session: { tenant_id: "_default", csrf_token: "csrf-test", tier: "owner" }, loading: false, refresh: vi.fn(), logout: vi.fn() }),
}));

import { ChildSafetyPage } from "@/pages/child-safety";

const BASE = "/v1/console/child-safety";
const status = {
  configured: true, enabled: true, profile: "child_6_9", timezone: "local",
  schedule: { mon: [], tue: [], wed: [], thu: [], fri: [], sat: [], sun: [] },
  lock: { mode: "none", until: null }, access: { allowed: true, reason: "no_schedule", until: null },
  login_locked_s: 0, profiles: ["novice", "teen_10_15", "child_6_9"], days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
};
const notify = {
  enabled: false, contact_name: "", channel: "in_app", address: "", detail: "type",
  triggers: { self_harm: true, grooming: true, repeated: true }, repeat_threshold: 5, language: "en", delivery: "in_app",
};
let puts: unknown[] = [];

function handlers(over: Record<string, unknown> = {}) {
  server.use(
    http.get(`${BASE}/status`, () => HttpResponse.json(status)),
    http.post(`${BASE}/login`, () => HttpResponse.json({ parent_token: "tok" })),
    http.get(`${BASE}/requests`, () => HttpResponse.json({
      requests: [{ id: "r1", ts: 1_700_000_000, kind: "tool_class", target: "web", rule_id: "TC-web", profile: "child_6_9", hits_24h: 3 }], grants: [] })),
    http.get(`${BASE}/channels`, () => HttpResponse.json({ channels: [
      { channel: "email", connected: false }, { channel: "telegram", connected: true }, { channel: "discord", connected: false }] })),
    http.get(`${BASE}/notify`, () => HttpResponse.json({ ...notify, ...over })),
    http.put(`${BASE}/notify`, async ({ request }) => {
      const b = await request.json() as Record<string, unknown>;
      puts.push(b);
      return HttpResponse.json({ ...notify, ...b, delivery: b.channel === "in_app" ? "in_app" : b.channel === "telegram" ? "bridge" : "not_connected" });
    }),
    http.get(`${BASE}/incidents`, () => HttpResponse.json({
      enabled: true, detail: "details", incidents: [
        { id: "i1", ts: 1_700_000_100, target: "self_harm", reason: "self_harm", kind: "prompt", rule_id: "SH1", profile: "teen_10_15" }] })),
  );
}
const LOGIN = { en: ["Parent password", "Log in"], de: ["Eltern-Passwort", "Anmelden"] };
async function login(lang: "en" | "de" = "en") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(<QueryClientProvider client={qc}><ChildSafetyPage /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText(LOGIN[lang][0]), { target: { value: "Sommer-2026!" } });
  fireEvent.click(screen.getByRole("button", { name: LOGIN[lang][1] }));
  await screen.findByTestId("parent-area");
}
afterEach(() => { cleanup(); puts = []; localStorage.clear(); });

describe("notification settings", () => {
  it("is off by default and shows the options only once switched on", async () => {
    handlers();
    await login();
    fireEvent.click(screen.getByRole("tab", { name: "Settings" }));
    const card = await screen.findByTestId("notify-card");
    expect(within(card).queryByLabelText("How to reach them")).toBeNull();
    fireEvent.click(within(card).getByRole("switch", { name: "Report incidents" }));
    expect(within(card).getByLabelText("How to reach them")).toBeInTheDocument();
    expect(within(card).getByLabelText("How much to show")).toBeInTheDocument();
  });

  it("says plainly that an external channel is not connected, and saves the parent's choice", async () => {
    handlers({ enabled: true, contact_name: "Oma" });
    await login();
    fireEvent.click(screen.getByRole("tab", { name: "Settings" }));
    const card = await screen.findByTestId("notify-card");
    await within(card).findByLabelText("How to reach them");
    expect(within(card).queryByTestId("notify-not-connected")).toBeNull();
    fireEvent.change(within(card).getByLabelText("How to reach them"), { target: { value: "email" } });
    expect(within(card).getByTestId("notify-not-connected")).toHaveTextContent(/not connected on this installation/);
    expect(within(card).getByRole("option", { name: "Telegram (connected)" })).toBeInTheDocument();
    expect(within(card).getByRole("option", { name: "Email (not connected)" })).toBeInTheDocument();
    fireEvent.change(within(card).getByLabelText("How to reach them"), { target: { value: "telegram" } });
    expect(within(card).getByTestId("notify-connected")).toHaveTextContent("Messages go out through your Telegram bridge.");
    expect(within(card).queryByTestId("notify-not-connected")).toBeNull();
    fireEvent.change(within(card).getByLabelText("How to reach them"), { target: { value: "email" } });
    fireEvent.change(within(card).getByLabelText("Address or number"), { target: { value: "oma@example.org" } });
    fireEvent.change(within(card).getByLabelText("How much to show"), { target: { value: "details" } });
    fireEvent.click(within(card).getByRole("button", { name: "Save notification settings" }));
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toMatchObject({ enabled: true, contact_name: "Oma", channel: "email", address: "oma@example.org", detail: "details" });
  });

  it("explains per channel where to find the address, behind a help button", async () => {
    handlers({ enabled: true, channel: "telegram" });
    await login();
    fireEvent.click(screen.getByRole("tab", { name: "Settings" }));
    const card = await screen.findByTestId("notify-card");
    await within(card).findByLabelText("Address or number");
    expect(within(card).queryByTestId("notify-help")).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "Where do I find this?" }));
    expect(within(card).getByTestId("notify-help")).toHaveTextContent("@userinfobot");
    fireEvent.change(within(card).getByLabelText("How to reach them"), { target: { value: "discord" } });
    expect(within(card).getByTestId("notify-help")).toHaveTextContent("Copy Channel ID");
    fireEvent.change(within(card).getByLabelText("How to reach them"), { target: { value: "whatsapp" } });
    expect(within(card).getByTestId("notify-help")).toHaveTextContent("country code");
    fireEvent.click(within(card).getByRole("button", { name: "Hide help" }));
    expect(within(card).queryByTestId("notify-help")).toBeNull();
  });

  it("lists reported incidents and shows how often a request was blocked", async () => {
    handlers({ enabled: true });
    await login();
    fireEvent.click(await screen.findByRole("tab", { name: /Requests/ }));
    const row = await screen.findByTestId("incident-row");
    expect(row).toHaveTextContent("Self-harm");
    expect(row).toHaveTextContent("SH1");
    expect(await screen.findByTestId("hits-24h")).toHaveTextContent("Blocked 3 times in the last 24 hours");
  });

  it("is available in German", async () => {
    localStorage.setItem("corvin.child-safety.lang", "de");
    handlers({ enabled: true });
    await login("de");
    fireEvent.click(screen.getByRole("tab", { name: "Einstellungen" }));
    const card = await screen.findByTestId("notify-card");
    expect(within(card).getByText("Vertrauensperson informieren")).toBeInTheDocument();
  });
});
