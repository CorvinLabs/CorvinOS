/** ADR-2343: the Team card offers the one next step, asks once before the first upload, and Join is one step for a teammate. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import type { RepositoryState, SyncResult } from "@/lib/api/projects";
import { TeamCard } from "@/pages/projects/team-card";
import { JoinDialog } from "@/pages/projects/join-dialog";
import { savedSentence, stateSentence, syncedSentence } from "@/pages/projects/team-logic";

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ session: { csrf_token: "c" } }) }));

const BASE_STATE: RepositoryState = { project_id: "alpha", one_repository: true, has_repository: true, kb: true, unsaved: 0, stays_here: 0, remote: null, address_problem: null, branch: "main",
  ahead: null, confirmed: false, note: null, file_name: "alpha.corvin.yaml" };
const result = (x: Partial<SyncResult> = {}): SyncResult => ({ ...BASE_STATE, remote: "https://h/t/a.git", confirmed: true, ahead: 0, saved: null, files: 0,
  left_out: [], joined_commits: 0, received: false, uploaded: 0, warnings: [], ...x });

let calls: { method: string; path: string; body: unknown }[];
let answer: (method: string, path: string, body: never) => [number, unknown];

beforeEach(() => {
  calls = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url).replace("/v1/console/projects", "");
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ method: init?.method ?? "GET", path, body });
    const [status, json] = answer(init?.method ?? "GET", path, body as never);
    return new Response(JSON.stringify(json), { status, headers: { "Content-Type": "application/json" } });
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const Where = () => { const l = useLocation(); return <p data-testid="where">{l.pathname}|{(l.state as { notice?: string } | null)?.notice}</p>; };
const show = (el: React.ReactNode) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><Routes><Route path="*" element={<>{el}<Where /></>} /></Routes></MemoryRouter>
  </QueryClientProvider>);

describe("the sentences", () => {
  it("names the state in plain words, one problem at a time", () => {
    expect(stateSentence({ ...BASE_STATE, one_repository: false })).toMatch(/second, hidden repository/);
    expect(stateSentence({ ...BASE_STATE, unsaved: 1 })).toBe("1 file not saved yet.");
    expect(stateSentence({ ...BASE_STATE, remote: "x", confirmed: true, unsaved: 2, ahead: 1 })).toBe("2 files not saved yet, 1 commit not uploaded yet.");
    expect(stateSentence({ ...BASE_STATE, remote: "x", confirmed: true, ahead: 0 })).toBe("Everything is saved and uploaded.");
  });
  it("says what was left out and why, never only a count", () => {
    expect(savedSentence(result({ files: 3, joined_commits: 5, left_out: [{ path: ".env", reason: "a password" }] })))
      .toBe("Knowledge base and tasks are now in the project's repository, with their history (5 commits). Saved 3 files. Left out: .env (a password).");
    expect(syncedSentence(result())).toBe("Synced: nothing new on either side.");
    expect(syncedSentence(result({ uploaded: 1, received: true }))).toBe("Synced: uploaded 1 commit, received your team's changes.");
  });
});

describe("the Team card", () => {
  it("goes from the address straight to the first upload, which asks once", async () => {
    answer = (m, p, body: { confirm?: string }) => {
      if (m === "GET") return [200, BASE_STATE];
      if (m === "PUT") return [200, { ...BASE_STATE, remote: "https://h/t/a.git" }];
      return p.endsWith("/sync") && body.confirm !== "https://h/t/a.git" ? [409, { detail: { message: "This uploads everything to h.", reason_class: "confirm_required", url: "https://h/t/a.git" } }]
        : [200, result({ uploaded: 4 })];
    };
    show(<TeamCard projectId="alpha" csrf="c" onChanged={() => undefined} />);
    fireEvent.click(await screen.findByTestId("team-share"));
    fireEvent.change(screen.getByTestId("team-address"), { target: { value: " https://h/t/a.git " } });
    fireEvent.click(screen.getByTestId("team-address-save"));
    expect((await screen.findByTestId("team-confirm")).textContent).toContain("This uploads everything to h.");
    expect(screen.queryByTestId("team-failed")).toBeNull();
    expect(calls.filter((x) => x.method !== "GET").map((x) => [x.path, x.body])).toEqual([
      ["/alpha/repository", { url: "https://h/t/a.git" }], ["/alpha/repository/sync", {}]]);
    fireEvent.click(screen.getByTestId("team-confirm-yes"));
    await waitFor(() => expect(screen.getByTestId("team-result").textContent).toBe("Synced: uploaded 4 commits."));
    expect(screen.getByTestId("team-file").getAttribute("href")).toBe("/v1/console/projects/alpha/project-file");
    expect(screen.queryByTestId("team-confirm")).toBeNull();
  });
  it("a conflict asks whose version counts, and a wrong address can be corrected", async () => {
    const shared = { ...BASE_STATE, remote: "https://h/t/typo.git", confirmed: true };
    answer = (m, p, body: { prefer?: string }) => m === "GET" ? [200, shared] : m === "PUT" ? [200, shared]
      : body.prefer ? [200, result({ received: true, remote: "https://h/t/typo.git" })] : [409, { detail: { message: "You and a teammate changed the same place in: README.md.", reason_class: "merge_conflict", files: ["README.md"] } }];
    show(<TeamCard projectId="alpha" csrf="c" onChanged={() => undefined} />);
    fireEvent.click(await screen.findByTestId("team-sync"));
    fireEvent.click(await screen.findByTestId("team-prefer-team"));
    await waitFor(() => expect(screen.getByTestId("team-result").textContent).toContain("received your team's changes"));
    expect(calls.filter((x) => x.method === "POST").map((x) => x.body)).toEqual([{}, { prefer: "team" }]);
    fireEvent.click(screen.getByTestId("team-address-change"));
    expect((screen.getByTestId("team-address") as HTMLInputElement).value).toBe("https://h/t/typo.git");
  });
  it("an address Corvin cannot use never blocks saving, and can be changed", async () => {
    answer = (m) => [200, m === "GET" ? { ...BASE_STATE, unsaved: 2, remote: "/srv/git/a.git", address_problem: "This is not a repository address Corvin can use." } : result()];
    show(<TeamCard projectId="alpha" csrf="c" onChanged={() => undefined} />);
    expect((await screen.findByTestId("team-address-problem")).textContent).toContain("not a repository address");
    expect(screen.getByTestId("team-state").textContent).toBe("2 files not saved yet.");
    expect((screen.getByTestId("team-sync") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("team-save") as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(screen.getByTestId("team-address-change"));
    expect((screen.getByTestId("team-address") as HTMLInputElement).value).toBe("");
  });
  it("a split project that already has an address can be saved without an upload", async () => {
    answer = (m) => [200, m === "GET" ? { ...BASE_STATE, one_repository: false, remote: "https://h/t/a.git" } : result()];
    show(<TeamCard projectId="alpha" csrf="c" onChanged={() => undefined} />);
    fireEvent.click(await screen.findByTestId("team-save"));
    await waitFor(() => expect(calls.at(-1)?.path === "/alpha/repository/save" || calls.some((x) => x.path.endsWith("/save"))).toBe(true));
    expect(calls.some((x) => x.path.endsWith("/sync"))).toBe(false);
  });
  it("offers Save for a project whose knowledge base is still apart, and shows a refusal in words", async () => {
    answer = (m) => m === "GET" ? [200, { ...BASE_STATE, one_repository: false }] : [409, { detail: { message: "The knowledge base is being written right now.", reason_class: "busy" } }];
    show(<TeamCard projectId="alpha" csrf="c" onChanged={() => undefined} />);
    fireEvent.click(await screen.findByTestId("team-save"));
    expect((await screen.findByTestId("team-failed")).textContent).toContain("being written right now");
    expect(screen.queryByTestId("team-file")).toBeNull();
  });
});

describe("Join a project", () => {
  const file = (text: string) => { const f = new File([text], "alpha.corvin.yaml"); Object.defineProperty(f, "text", { value: async () => text }); return f; };
  it("choosing the file is the only step: it opens the project and says where its tasks are", async () => {
    answer = () => [201, { project: { id: "alpha" }, warnings: ["One note."] }];
    show(<JoinDialog open onOpenChange={() => undefined} />);
    fireEvent.change(screen.getByTestId("join-file"), { target: { files: [file("corvin_project: 1\n")] } });
    await waitFor(() => expect(screen.getByTestId("where").textContent).toMatch(/^\/app\/projects\/alpha\|You have the project\..*One note\.$/));
    expect(calls[0]).toEqual({ method: "POST", path: "/join", body: { project_file: "corvin_project: 1\n" } });
  });
  it("a project that is already there is opened, not an error; a real refusal stays in the dialog", async () => {
    answer = (_m, _p, b: { url: string }) => b.url === "https://h/a/b" ? [409, { detail: { message: "x", reason_class: "already_joined", project_id: "beta" } }]
      : [409, { detail: { message: "This computer has no access to that repository.", reason_class: "remote_access" } }];
    show(<JoinDialog open onOpenChange={() => undefined} />);
    fireEvent.change(screen.getByTestId("join-address"), { target: { value: "https://h/c/d" } });
    fireEvent.click(screen.getByTestId("join-submit"));
    expect((await screen.findByTestId("join-error")).textContent).toContain("no access");
    fireEvent.change(screen.getByTestId("join-address"), { target: { value: "https://h/a/b" } });
    fireEvent.click(screen.getByTestId("join-submit"));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toContain("/app/projects/beta"));
  });
});
