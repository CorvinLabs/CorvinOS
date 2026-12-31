/** T-0004 in the UI: a child types a PIN to start; the parent adds children, can show a forgotten PIN and sets times. */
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
const empty = { mon: [], tue: [], wed: [], thu: [], fri: [], sat: [], sun: [] };
const status = (over: Record<string, unknown> = {}) => ({
  configured: true, enabled: true, profile: "child_6_9", timezone: "local", schedule: empty,
  lock: { mode: "none", until: null }, access: { allowed: true, reason: "no_schedule", until: null },
  login_locked_s: 0, profiles: ["novice", "teen_10_15", "child_6_9"], days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
  has_children: true, active_child: null, pin_locked_s: 0, ...over,
});
interface Seen { method: string; path: string; csrf: string | null; parent: string | null; body: unknown }
let seen: Seen[] = [];
const rec = (path: string) => async ({ request }: { request: Request }) => {
  let body: unknown = null;
  try { body = await request.clone().json(); } catch { /* none */ }
  seen.push({ method: request.method, path, csrf: request.headers.get("x-csrf-token"), parent: request.headers.get("x-parent-token"), body });
};
const kid = { id: "c1", name: "Mia", profile: "child_6_9", schedule: empty, timezone: "local", active: false };

function renderIt() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(<QueryClientProvider client={qc}><ChildSafetyPage /></QueryClientProvider>);
}
afterEach(() => { cleanup(); seen = []; localStorage.clear(); });

describe("child PIN entry", () => {
  it("asks for a PIN, sends it with CSRF and no parent token, and shows who is using it", async () => {
    let active = false;
    server.use(
      http.get(`${BASE}/status`, () => HttpResponse.json(status(active ? { active_child: { name: "Mia", profile: "child_6_9", until: 4_000_000_000 } } : {}))),
      http.post(`${BASE}/child/enter`, async (ctx) => { await rec("enter")(ctx); active = true; return HttpResponse.json(status()); }),
      http.post(`${BASE}/child/leave`, async (ctx) => { await rec("leave")(ctx); active = false; return HttpResponse.json(status()); }),
    );
    renderIt();
    const card = await screen.findByTestId("child-entry");
    fireEvent.change(within(card).getByLabelText("Your PIN"), { target: { value: "47x11" } });   // digits only
    fireEvent.click(within(card).getByRole("button", { name: "Start" }));
    await waitFor(() => expect(seen.some((s) => s.path === "enter")).toBe(true));
    expect(seen.find((s) => s.path === "enter")).toMatchObject({ method: "POST", csrf: "csrf-test", parent: null, body: { pin: "4711" } });
    expect(await screen.findByTestId("child-active")).toHaveTextContent("Hello Mia!");
    fireEvent.click(screen.getByRole("button", { name: "I'm done" }));
    await waitFor(() => expect(seen.some((s) => s.path === "leave")).toBe(true));
    expect(await screen.findByTestId("child-entry")).toBeInTheDocument();
  });

  it("explains a wrong PIN and a lockout, and hides itself when no child exists", async () => {
    server.use(
      http.get(`${BASE}/status`, () => HttpResponse.json(status({ pin_locked_s: 30 }))),
      http.post(`${BASE}/child/enter`, () => HttpResponse.json({ detail: "wrong PIN" }, { status: 400 })),
    );
    renderIt();
    const card = await screen.findByTestId("child-entry");
    expect(within(card).getByRole("button", { name: "Start" })).toBeDisabled();
    expect(card).toHaveTextContent("Try again in 30 s");
    cleanup();
    server.use(http.get(`${BASE}/status`, () => HttpResponse.json(status({ has_children: false }))));
    renderIt();
    await screen.findByTestId("child-safety-page");
    expect(screen.queryByTestId("child-entry")).toBeNull();
  });
});

describe("parent Children tab", () => {
  function handlers() {
    server.use(
      http.get(`${BASE}/status`, () => HttpResponse.json(status())),
      http.post(`${BASE}/login`, () => HttpResponse.json({ parent_token: "tok" })),
      http.get(`${BASE}/requests`, () => HttpResponse.json({ requests: [], grants: [] })),
      http.get(`${BASE}/notify`, () => HttpResponse.json({ enabled: false, contact_name: "", channel: "in_app", address: "", detail: "type",
        triggers: { self_harm: true, grooming: true, repeated: true }, repeat_threshold: 5, delivery: "in_app" })),
      http.get(`${BASE}/incidents`, () => HttpResponse.json({ enabled: false, incidents: [] })),
      http.get(`${BASE}/children`, () => HttpResponse.json({ children: [kid], max: 8 })),
      http.post(`${BASE}/children`, async (ctx) => { await rec("add")(ctx); return HttpResponse.json({ id: "c2", name: "Ben", pin: "2468" }); }),
      http.post(`${BASE}/children/c1/pin/reveal`, async (ctx) => { await rec("reveal")(ctx); return HttpResponse.json({ pin: "1357" }); }),
      http.put(`${BASE}/children/c1`, async (ctx) => { await rec("update")(ctx); return HttpResponse.json({ children: [kid], max: 8 }); }),
    );
  }
  async function open() {
    renderIt();
    fireEvent.change(await screen.findByLabelText("Parent password"), { target: { value: "Sommer-2026!" } });
    fireEvent.click(screen.getByRole("button", { name: "Log in" }));
    await screen.findByTestId("parent-area");
    fireEvent.click(screen.getByRole("tab", { name: "Children" }));
    return screen.findByTestId("children-tab");
  }

  it("adds a child and shows the new PIN once; shows a forgotten PIN on demand (parent token + CSRF)", async () => {
    handlers();
    const tab = await open();
    const row = await within(tab).findByTestId("child-row");
    expect(row).toHaveTextContent("Mia");
    expect(within(tab).queryByTestId("pin-shown")).toBeNull();
    fireEvent.click(within(row).getByRole("button", { name: "Show PIN" }));
    expect(await within(row).findByTestId("pin-shown")).toHaveTextContent("1357");
    expect(seen.find((s) => s.path === "reveal")).toMatchObject({ method: "POST", csrf: "csrf-test", parent: "tok" });
    fireEvent.change(within(tab).getByLabelText("Name"), { target: { value: "Ben" } });
    fireEvent.change(within(tab).getByLabelText("Profile"), { target: { value: "teen_10_15" } });
    fireEvent.click(within(tab).getByRole("button", { name: "Add child" }));
    expect(await within(tab).findByTestId("child-added")).toHaveTextContent("Ben was added. PIN: 2468");
    expect(seen.find((s) => s.path === "add")).toMatchObject({ csrf: "csrf-test", parent: "tok", body: { name: "Ben", profile: "teen_10_15" } });
  });

  it("edits one child's own schedule", async () => {
    handlers();
    const tab = await open();
    const row = await within(tab).findByTestId("child-row");
    fireEvent.click(within(row).getByRole("button", { name: "Times" }));
    const mon = within(await within(row).findByTestId("child-schedule")).getByTestId("day-mon");
    fireEvent.click(within(mon).getByRole("button", { name: /Add/ }));
    fireEvent.click(within(row).getByRole("button", { name: "Save schedule" }));
    await waitFor(() => expect(seen.some((s) => s.path === "update")).toBe(true));
    const body = seen.find((s) => s.path === "update")!.body as { schedule: { mon: string[][] } };
    expect(body.schedule.mon).toEqual([["15:00", "18:00"]]);
  });

  it("is available in German", async () => {
    localStorage.setItem("corvin.child-safety.lang", "de");
    handlers();
    renderIt();
    fireEvent.change(await screen.findByLabelText("Eltern-Passwort"), { target: { value: "Sommer-2026!" } });
    fireEvent.click(screen.getByRole("button", { name: "Anmelden" }));
    await screen.findByTestId("parent-area");
    fireEvent.click(screen.getByRole("tab", { name: "Kinder" }));
    expect(await screen.findByText("Kind hinzufügen")).toBeInTheDocument();
  });
});
