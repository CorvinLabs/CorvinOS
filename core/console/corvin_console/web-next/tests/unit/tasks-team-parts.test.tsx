/** Team members in the UI (ADR-2337 review R7): the assignee picker reads the CARD's board register (a project card's
 *  members, not the workspace's), sends the login, labels an inactive current assignee, and the week view moves by ISO
 *  week - through the real components and the real API client against the msw server. */
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { server } from "../fixtures/server";
import { KbAssigneeField, TeamWeekView } from "@/pages/tasks/team-parts";
import type { Item } from "@/lib/api/task-tracking";

afterEach(cleanup);

const wrap = (ui: React.ReactElement) =>
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>);
const item = (assignee: string | null) =>
  ({ id: "c1", kind: "task", title: "T-0001 · x", status: "open", assignee, external_ref: "kb:u1", labels: ["kb", "prj-alpha"] }) as unknown as Item;
const member = (member_id: string, github_login: string, extra = {}) =>
  ({ member_id, github_login, display_name: "", kind: "human", verified: false, active: true, erased: false, added: "", ...extra });

describe("the assignee picker", () => {
  it("reads the card's project register and sends the login", async () => {
    const asked: string[] = [];
    let sent: unknown = null;
    server.use(
      http.get("*/task-tracking/team/members", ({ request }) => {
        asked.push(new URL(request.url).search);
        return HttpResponse.json({ members: [member("M-0001", "bob")], error: null, me: null });
      }),
      http.post("*/task-tracking/items/c1/kb-assign", async ({ request }) => {
        sent = await request.json();
        return HttpResponse.json({ ...item("bob"), assignee_id: "M-0001", collaborator_ids: [] });
      }),
    );
    wrap(<KbAssigneeField item={item(null)} csrf="t" scope="project:alpha" onSaved={() => {}} />);
    const picker = await screen.findByTestId("kb-assignee");
    await waitFor(() => expect(picker).toBeEnabled());
    expect(asked).toEqual(["?scope=project%3Aalpha"]);
    fireEvent.change(picker, { target: { value: "bob" } });
    await waitFor(() => expect(sent).toEqual({ assignee: "bob" }));
  });

  it("labels an inactive current assignee instead of showing Unassigned", async () => {
    server.use(http.get("*/task-tracking/team/members", () =>
      HttpResponse.json({ members: [member("M-0001", "bob", { active: false })], error: null, me: null })));
    wrap(<KbAssigneeField item={item("bob")} csrf="t" onSaved={() => {}} />);
    const picker = await screen.findByTestId("kb-assignee");
    await waitFor(() => expect((picker as HTMLSelectElement).selectedOptions[0]?.textContent).toBe("bob (inactive)"));
  });
});

describe("the week view", () => {
  it("asks for the shown ISO week and moves by one week", async () => {
    const weeks: string[] = [];
    server.use(http.get("*/task-tracking/kb/week", ({ request }) => {
      const w = new URL(request.url).searchParams.get("week") ?? "";
      weeks.push(w);
      return HttpResponse.json({ week: w, start: "2026-11-30T00:00:00+00:00", end: "2026-12-07T00:00:00+00:00", people: [] });
    }));
    wrap(<TeamWeekView />);
    const label = await screen.findByTestId("team-week-label");
    const first = label.textContent ?? "";
    fireEvent.click(screen.getByRole("button", { name: "Next week" }));
    await waitFor(() => expect(label.textContent).not.toBe(first));
    await waitFor(() => expect(weeks).toContain(label.textContent));
    expect(await screen.findByTestId("team-week-empty")).toBeTruthy();
  });
});
