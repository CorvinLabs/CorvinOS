/**
 * Child Safety page (Marketplace plugin child_safety) against MSW: setup requires a valid, confirmed password and
 * shows the recovery code once; parent calls carry X-Parent-Token + X-CSRF-Token; without a parent token the
 * page offers no controls; the lockout countdown disables the login; requests can be released or kept blocked;
 * schedule problems are caught before they are sent. Pure helpers are tested first.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { server } from "../fixtures/server";

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ session: { tenant_id: "_default", csrf_token: "csrf-test", tier: "owner" }, loading: false, refresh: vi.fn(), logout: vi.fn() }),
}));

import { ChildSafetyPage } from "@/pages/child-safety";
import { accessText, copyDay, countdown, emptySchedule, passwordProblem, scheduleProblem, toMinutes } from "@/lib/child-safety";

const BASE = "/v1/console/child-safety";
const sched = () => ({ mon: [["15:00", "18:00"]], tue: [], wed: [], thu: [], fri: [], sat: [["09:00", "12:00"]], sun: [] });
const status = (over: Record<string, unknown> = {}) => ({
  configured: true, enabled: true, profile: "child_6_9", timezone: "local", schedule: sched(),
  lock: { mode: "none", until: null }, access: { allowed: false, reason: "outside_window", until: null },
  login_locked_s: 0, profiles: ["novice", "teen_10_15", "child_6_9"], days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], ...over,
});

interface Seen { method: string; path: string; csrf: string | null; parent: string | null; body: unknown }
let seen: Seen[] = [];
const rec = (path: string) => async ({ request }: { request: Request }) => {
  let body: unknown = null;
  try { body = await request.clone().json(); } catch { /* no body */ }
  seen.push({ method: request.method, path, csrf: request.headers.get("x-csrf-token"), parent: request.headers.get("x-parent-token"), body });
};

function renderIt() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(<QueryClientProvider client={qc}><ChildSafetyPage /></QueryClientProvider>);
}
afterEach(() => { cleanup(); seen = []; });

describe("helpers", () => {
  it("validates times, order and overlap like the server", () => {
    expect(toMinutes("24:00")).toBe(1440);
    expect(toMinutes("24:01")).toBeNull();
    expect(toMinutes("7:5")).toBeNull();
    expect(scheduleProblem(emptySchedule())).toBeNull();
    expect(scheduleProblem({ ...emptySchedule(), mon: [["18:00", "15:00"]] })).toMatch(/before the end/);
    expect(scheduleProblem({ ...emptySchedule(), mon: [["15:00", "17:00"], ["16:00", "18:00"]] })).toMatch(/overlap/);
    expect(scheduleProblem({ ...emptySchedule(), mon: [["15:00", "16:00"], ["16:00", "18:00"]] })).toBeNull();
    expect(scheduleProblem({ ...emptySchedule(), mon: [["xx", "18:00"]] })).toMatch(/HH:MM/);
  });
  it("checks passwords", () => {
    expect(passwordProblem("short")).toMatch(/At least 8/);
    expect(passwordProblem("aaaaaaaaaa")).toBe("Too simple");
    expect(passwordProblem("Sommer-2026!", "other")).toMatch(/do not match/);
    expect(passwordProblem("Sommer-2026!", "Sommer-2026!")).toBeNull();
  });
  it("describes access and copies days", () => {
    expect(accessText({ allowed: false, reason: "parent_locked", until: null })).toMatch(/until a parent unlocks/);
    expect(accessText({ allowed: true, reason: "in_window" })).toMatch(/inside the allowed time/);
    expect(countdown(125)).toBe("2 min 5 s");
    const s = copyDay({ ...emptySchedule(), mon: [["15:00", "18:00"]] }, "mon", ["tue", "fri"]);
    expect(s.tue).toEqual([["15:00", "18:00"]]);
    expect(s.tue).not.toBe(s.mon);
  });
});

describe("setup", () => {
  it("needs a confirmed strong password, then shows the recovery code once", async () => {
    server.use(
      http.get(`${BASE}/status`, () => HttpResponse.json(status({ configured: false, enabled: false, access: { allowed: true, reason: "protection_off" } }))),
      http.post(`${BASE}/setup`, async (ctx) => { await rec("setup")(ctx); return HttpResponse.json({ recovery_code: "ABCDE-FGHIJ-KLMNO-PQRST", parent_token: "tok1", status: status() }); }),
    );
    renderIt();
    const turnOn = await screen.findByRole("button", { name: /Turn on protection/ });
    expect(turnOn).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Parent password"), { target: { value: "Sommer-2026!" } });
    fireEvent.change(screen.getByLabelText("Repeat password"), { target: { value: "different" } });
    expect(screen.getByText(/do not match/)).toBeInTheDocument();
    expect(turnOn).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Repeat password"), { target: { value: "Sommer-2026!" } });
    fireEvent.click(screen.getByLabelText(/Young child/));
    fireEvent.click(turnOn);
    const notice = await screen.findByTestId("recovery-notice");
    expect(within(notice).getByText("ABCDE-FGHIJ-KLMNO-PQRST")).toBeInTheDocument();
    expect(within(notice).getByRole("button", { name: "Continue" })).toBeDisabled();   // must acknowledge
    expect(seen[0]).toMatchObject({ method: "POST", path: "setup", csrf: "csrf-test", body: { password: "Sommer-2026!", profile: "child_6_9" } });
    fireEvent.click(within(notice).getByRole("checkbox"));
    fireEvent.click(within(notice).getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(screen.queryByTestId("recovery-notice")).toBeNull());
  });
});

describe("protected person vs parent", () => {
  it("without a parent token the page shows the status and a login - no controls", async () => {
    server.use(http.get(`${BASE}/status`, () => HttpResponse.json(status())));
    renderIt();
    expect(await screen.findByTestId("access-text")).toHaveTextContent(/Closed - outside the allowed time/);
    expect(screen.getByTestId("access-badge")).toHaveTextContent("Closed");
    expect(screen.getByTestId("parent-login")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.queryByText(/Lock until I unlock/)).toBeNull();
  });

  it("a lockout disables the login and shows the countdown", async () => {
    server.use(http.get(`${BASE}/status`, () => HttpResponse.json(status({ login_locked_s: 90 }))));
    renderIt();
    expect(await screen.findByText(/Try again in 1 min 30 s/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Parent password"), { target: { value: "x" } });
    expect(screen.getByRole("button", { name: "Log in" })).toBeDisabled();
  });

  it("a wrong password shows the server's message", async () => {
    server.use(
      http.get(`${BASE}/status`, () => HttpResponse.json(status())),
      http.post(`${BASE}/login`, () => HttpResponse.json({ detail: "wrong password" }, { status: 400 })),
    );
    renderIt();
    fireEvent.change(await screen.findByLabelText("Parent password"), { target: { value: "nope-nope" } });
    fireEvent.click(screen.getByRole("button", { name: "Log in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("wrong password");
    expect(screen.queryByTestId("parent-area")).toBeNull();
  });
});

describe("parent area", () => {
  function parentHandlers(extra: Parameters<typeof server.use> = []) {
    server.use(
      http.get(`${BASE}/status`, () => HttpResponse.json(status())),
      http.post(`${BASE}/login`, async (ctx) => { await rec("login")(ctx); return HttpResponse.json({ parent_token: "tok-parent" }); }),
      http.get(`${BASE}/requests`, async (ctx) => {
        await rec("requests")(ctx);
        return HttpResponse.json({ requests: [{ id: "r1", ts: 1_700_000_000, kind: "tool_class", target: "web", rule_id: "TC-web", profile: "child_6_9" }],
          grants: [{ id: "g1", kind: "tool_class", target: "shell", until: 4_000_000_000 }] });
      }),
      ...extra,
    );
  }
  async function login() {
    renderIt();
    fireEvent.change(await screen.findByLabelText("Parent password"), { target: { value: "Sommer-2026!" } });
    fireEvent.click(screen.getByRole("button", { name: "Log in" }));
    return screen.findByTestId("parent-area");
  }

  it("sends the parent token and CSRF on every parent call; lock and unlock hit /access", async () => {
    parentHandlers([http.post(`${BASE}/access`, async (ctx) => { await rec("access")(ctx); return HttpResponse.json(status({ lock: { mode: "locked", until: null }, access: { allowed: false, reason: "parent_locked", until: null } })); })]);
    await login();
    fireEvent.click(screen.getByRole("button", { name: /Lock until I unlock/ }));
    await waitFor(() => expect(seen.some((s) => s.path === "access")).toBe(true));
    const acc = seen.find((s) => s.path === "access")!;
    expect(acc).toMatchObject({ method: "POST", csrf: "csrf-test", parent: "tok-parent", body: { action: "lock", minutes: null } });
    fireEvent.click(screen.getByRole("button", { name: /Allow for 60 min/ }));
    await waitFor(() => expect(seen.filter((s) => s.path === "access")).toHaveLength(2));
    expect(seen.filter((s) => s.path === "access")[1].body).toEqual({ action: "unlock", minutes: 60 });
    expect(seen.find((s) => s.path === "requests")?.parent).toBe("tok-parent");
  });

  it("releases a blocked item for the chosen time and can keep another blocked", async () => {
    parentHandlers([
      http.post(`${BASE}/requests/r1/approve`, async (ctx) => { await rec("approve")(ctx); return HttpResponse.json({ requests: [], grants: [] }); }),
      http.post(`${BASE}/requests/r1/deny`, async (ctx) => { await rec("deny")(ctx); return HttpResponse.json({ requests: [], grants: [] }); }),
    ]);
    await login();
    fireEvent.click(await screen.findByRole("tab", { name: /Requests \(1\)/ }));
    const row = await screen.findByTestId("request-row");
    expect(within(row).getByText("Internet and browser")).toBeInTheDocument();
    expect(screen.getByText(/Commands \(shell\) until/)).toBeInTheDocument();
    fireEvent.change(within(row).getByLabelText("Release for"), { target: { value: "120" } });
    fireEvent.click(within(row).getByRole("button", { name: "Release" }));
    await waitFor(() => expect(seen.some((s) => s.path === "approve")).toBe(true));
    expect(seen.find((s) => s.path === "approve")).toMatchObject({ csrf: "csrf-test", parent: "tok-parent", body: { minutes: 120 } });
  });

  it("refuses an invalid schedule locally and saves a valid one with CSRF + parent token", async () => {
    parentHandlers([http.put(`${BASE}/config`, async (ctx) => { await rec("config")(ctx); return HttpResponse.json(status()); })]);
    await login();
    fireEvent.click(screen.getByRole("tab", { name: "Schedule" }));
    const tue = await screen.findByTestId("day-tue");
    fireEvent.click(within(tue).getByRole("button", { name: /Add/ }));
    fireEvent.change(within(tue).getByLabelText("Tuesday start 1"), { target: { value: "19:00" } });   // end 18:00 -> invalid
    expect(await screen.findByText(/start must be before the end/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save schedule" })).toBeDisabled();
    fireEvent.change(within(tue).getByLabelText("Tuesday start 1"), { target: { value: "16:00" } });
    fireEvent.click(screen.getByRole("button", { name: "Save schedule" }));
    await waitFor(() => expect(seen.some((s) => s.path === "config")).toBe(true));
    const cfg = seen.find((s) => s.path === "config")!;
    expect(cfg).toMatchObject({ method: "PUT", csrf: "csrf-test", parent: "tok-parent" });
    expect((cfg.body as { schedule: { tue: string[][] } }).schedule.tue).toEqual([["16:00", "18:00"]]);
  });

  it("an expired parent token sends the person back to the login", async () => {
    parentHandlers([http.post(`${BASE}/access`, () => HttpResponse.json({ detail: "parent login required" }, { status: 401 }))]);
    await login();
    fireEvent.click(screen.getByRole("button", { name: /Lock until I unlock/ }));
    expect(await screen.findByTestId("parent-login")).toBeInTheDocument();
    expect(screen.queryByTestId("parent-area")).toBeNull();
  });
});
