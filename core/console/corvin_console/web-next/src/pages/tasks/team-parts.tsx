/**
 * Team members and attributed work on knowledge-base boards: the assignee picker of a KB card, its
 * change history, the weekly "who works on what" view and the member register. Every write goes
 * through the knowledge base (`kb assign`, `kb member`); nothing here stores state of its own.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BadgeCheck, ChevronLeft, ChevronRight, Loader2, ShieldCheck, Trash2, UserPlus } from "lucide-react";
import { Markdown } from "@/components/markdown";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import {
  addTeamMember, changeTeamMember, getKbBody, getKbHistory, getKbWeek, getTeamMembers, kbAssign, verifyTeamMember,
  type Item, type TeamMember,
} from "@/lib/api/task-tracking";
import { formatUtc } from "./format";
import { assignable, historyText, isoWeek, shiftWeek, whoDid } from "./team-logic";
import { askConfirm } from "@/lib/dialogs";

const inputCls = "h-8 w-full rounded-md border bg-background px-2 text-sm disabled:opacity-60";
const MEMBERS_KEY = (scope?: string) => ["task-tracking", "team-members", scope ?? ""] as const;

function errText(e: unknown): string {
  return e instanceof Error ? e.message : "Request failed";   // ApiError formats the server's detail.message
}

/** The assignee of a KB card: a member of the board's knowledge base, written by `kb assign`. */
export function KbAssigneeField({ item, csrf, scope, disabled, onSaved }: {
  item: Item; csrf: string; scope?: string; disabled?: boolean; onSaved: (fresh: Item) => void;
}) {
  const qc = useQueryClient();
  const mq = useQuery({ queryKey: MEMBERS_KEY(scope), queryFn: ({ signal }) => getTeamMembers(scope, signal), staleTime: 30_000 });
  const [err, setErr] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: (who: string) => kbAssign(item.id, { assignee: who }, csrf),
    onSuccess: (fresh) => { setErr(null); onSaved(fresh); qc.invalidateQueries({ queryKey: ["task-tracking"] }); },
    onError: (e) => setErr(errText(e)),
  });
  const all = mq.data?.members ?? [];
  const members = assignable(all);
  const current = members.find((m) => m.github_login === item.assignee || m.member_id === item.assignee);
  // the value sent is the LOGIN: the server resolves it in the card's own knowledge base, so a picker that listed
  // another board's register can only be refused there, never assign another person who happens to share an id
  const value = current?.github_login ?? (item.assignee ? "__other" : "");
  const registerError = mq.data?.error ?? null;
  return (
    <div className="space-y-1">
      <select aria-label="Assignee" data-testid="kb-assignee" className={inputCls} value={value}
        disabled={disabled || save.isPending || mq.isLoading || mq.isError}
        onChange={(e) => { if (e.target.value !== "__other") save.mutate(e.target.value); }}>
        <option value="">Unassigned</option>
        {value === "__other" && <option value="__other">{otherLabel(all, item.assignee)}</option>}
        {members.map((m) => (
          <option key={m.member_id} value={m.github_login}>{m.github_login}{m.kind === "agent" ? " (agent)" : ""}{m.verified ? " ✓" : ""}</option>
        ))}
      </select>
      {mq.isError && <p role="alert" className="text-[11px] text-destructive" data-testid="kb-assignee-error">{errText(mq.error)}</p>}
      {registerError && <p role="alert" className="text-[11px] text-destructive" data-testid="kb-assignee-error">The team register is invalid: {registerError}</p>}
      {members.length === 0 && !mq.isLoading && !mq.isError && !registerError && (
        <p className="text-[11px] text-muted-foreground">No team members yet - add them in the Team view.</p>
      )}
      {err && <p role="alert" className="text-[11px] text-destructive">{err}</p>}
    </div>
  );
}

/** The label of a current assignee the picker cannot offer: a former member, an inactive one, or a raw id. */
function otherLabel(all: TeamMember[], assignee: string | null): string {
  const m = all.find((x) => x.github_login === assignee || x.member_id === assignee);
  if (assignee === "former member" || m?.erased) return "former member";
  if (m && !m.active) return `${m.github_login} (inactive)`;
  return assignee ?? "";
}

/** The full description of a KB card, read from its knowledge-base file and shown as Markdown. */
export function KbBodySection({ itemId }: { itemId: string }) {
  const q = useQuery({ queryKey: ["task-tracking", "kb-body", itemId], queryFn: ({ signal }) => getKbBody(itemId, signal),
    refetchInterval: 15_000 });
  return (
    <section className="space-y-1.5" data-testid="kb-body">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Full description</h3>
      {q.isLoading && <p className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3 w-3 animate-spin" />Loading…</p>}
      {q.isError && <p className="text-xs text-destructive">Could not read the description from the knowledge base: {errText(q.error)}</p>}
      {q.data && (q.data.body.trim()
        ? <div className="max-h-[60vh] overflow-auto rounded-md border bg-muted/20 p-3 text-sm"><Markdown text={q.data.body} blockRemoteImages /></div>
        : <p className="text-xs text-muted-foreground">This item has no description in the knowledge base yet.</p>)}
      {q.data?.truncated && <p className="text-xs text-muted-foreground">The description is longer than the display limit; open <code>{q.data.path}</code> for the rest.</p>}
      {q.data && <p className="text-[11px] text-muted-foreground">Source: <code>{q.data.path}</code></p>}
    </section>
  );
}

/** Who changed what on a KB card, read from the knowledge base's own audit log. */
export function KbHistorySection({ itemId }: { itemId: string }) {
  const q = useQuery({ queryKey: ["task-tracking", "kb-history", itemId], queryFn: ({ signal }) => getKbHistory(itemId, signal),
    refetchInterval: 10_000 });
  const rows = [...(q.data?.history ?? [])].reverse();
  return (
    <section className="space-y-1.5" data-testid="kb-history">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Changes in the knowledge base{q.data && <span className="ml-1 font-normal tabular-nums">({rows.length})</span>}
      </h3>
      {q.isLoading && <p className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3 w-3 animate-spin" />Loading…</p>}
      {q.isError && <p className="text-xs text-destructive">Could not read the knowledge base's history: {errText(q.error)}</p>}
      {rows.length > 0 && (
        <ol className="space-y-1.5 border-l pl-3">
          {rows.map((h, i) => (
            <li key={`${h.ts}-${i}`} className="text-xs">
              <div className="flex flex-wrap items-baseline gap-x-2">
                <span className="font-medium">{whoDid(h)}</span>
                <span className="text-muted-foreground">{formatUtc(h.ts)}{h.via ? ` · via ${h.via}` : ""}</span>
              </div>
              <div className="text-muted-foreground">{historyText(h)}</div>
            </li>
          ))}
        </ol>
      )}
      <p className="text-[11px] text-muted-foreground">
        Names come from the board&apos;s team register; an erased member reads &quot;former member&quot;. Attribution, not proof of identity.
      </p>
    </section>
  );
}

/** Who worked on which task in one ISO week (derived from the knowledge base's audit log). */
export function TeamWeekView({ scope, onSelectKbId }: { scope?: string; onSelectKbId?: (kbId: string) => void }) {
  const [week, setWeek] = useState(() => isoWeek(new Date()));
  const q = useQuery({ queryKey: ["task-tracking", "kb-week", scope ?? "", week], queryFn: ({ signal }) => getKbWeek(week, scope, signal) });
  return (
    <section className="space-y-3" data-testid="team-week">
      <div className="flex items-center gap-2">
        <h2 className="text-sm font-semibold">Who works on what</h2>
        <div className="ml-auto flex items-center gap-1">
          <Button size="icon" variant="ghost" className="h-7 w-7" aria-label="Previous week" onClick={() => setWeek((w) => shiftWeek(w, -1))}><ChevronLeft className="h-4 w-4" /></Button>
          <span className="min-w-[6.5rem] text-center text-sm tabular-nums" data-testid="team-week-label">{week}</span>
          <Button size="icon" variant="ghost" className="h-7 w-7" aria-label="Next week" onClick={() => setWeek((w) => shiftWeek(w, 1))}><ChevronRight className="h-4 w-4" /></Button>
        </div>
      </div>
      {q.data && <p className="text-xs text-muted-foreground">{formatUtc(q.data.start)} to {formatUtc(q.data.end)} (UTC). A task counts for a person while it was in progress and assigned to them, or when it was finished this week while assigned to them.</p>}
      {q.isLoading && <p className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />Reading the knowledge base…</p>}
      {q.isError && <p className="text-sm text-destructive">{errText(q.error)}</p>}
      {q.data && q.data.people.length === 0 && <p className="text-sm text-muted-foreground" data-testid="team-week-empty">Nothing was in progress or finished in {q.data.week}.</p>}
      <div className="grid gap-3 md:grid-cols-2">
        {q.data?.people.map((p) => (
          <div key={p.member_id ?? "-"} className="rounded-md border p-3" data-testid="team-week-person">
            <div className="mb-1.5 flex items-baseline gap-2">
              <span className="font-medium">{p.login}</span>
              <span className="text-xs text-muted-foreground">{p.in_progress.length} in progress · {p.done.length} finished</span>
            </div>
            <ul className="space-y-0.5 text-sm">
              {p.in_progress.map((t) => (
                <li key={`p-${t.id}`}><button type="button" className="text-left hover:underline" onClick={() => onSelectKbId?.(t.id)}>
                  <span className="tabular-nums text-muted-foreground">{t.id}</span> {t.title}
                  {p.done.some((x) => x.id === t.id) && <span className="text-muted-foreground"> (finished)</span>}</button></li>
              ))}
              {p.done.filter((t) => !p.in_progress.some((x) => x.id === t.id)).map((t) => (
                <li key={`d-${t.id}`}><button type="button" className="text-left text-muted-foreground hover:underline" onClick={() => onSelectKbId?.(t.id)}>
                  <span className="tabular-nums">{t.id}</span> {t.title} (finished)</button></li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </section>
  );
}

/** The member register of the board's knowledge base: add, verify (GitHub token, used once), deactivate, erase. */
export function TeamMembersPanel({ scope, csrf }: { scope?: string; csrf: string }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: MEMBERS_KEY(scope), queryFn: ({ signal }) => getTeamMembers(scope, signal) });
  const [login, setLogin] = useState("");
  const [name, setName] = useState("");
  const [kind, setKind] = useState<"human" | "agent">("human");
  const [err, setErr] = useState<string | null>(null);
  const [verifyFor, setVerifyFor] = useState<TeamMember | null>(null);
  const [token, setToken] = useState("");
  const [verifyErr, setVerifyErr] = useState<string | null>(null);
  const done = () => { setErr(null); qc.invalidateQueries({ queryKey: ["task-tracking"] }); };
  const add = useMutation({
    mutationFn: () => addTeamMember({ login: login.trim(), name: name.trim(), kind }, csrf, scope),
    onSuccess: () => { setLogin(""); setName(""); done(); },
    onError: (e) => setErr(errText(e)),
  });
  const change = useMutation({
    mutationFn: (v: { id: string; change: "unverify" | "deactivate" | "activate" | "erase" }) => changeTeamMember(v.id, v.change, csrf, scope),
    onSuccess: done, onError: (e) => setErr(errText(e)),
  });
  const verify = useMutation({
    mutationFn: (v: { id: string; token: string }) => verifyTeamMember(v.id, v.token, csrf, scope),
    onSuccess: () => { setVerifyFor(null); setToken(""); setVerifyErr(null); done(); },
    onError: (e) => { setToken(""); setVerifyErr(errText(e)); },   // shown INSIDE the dialog, not behind its overlay
  });
  const ms = q.data?.members ?? [];
  return (
    <section className="space-y-3" data-testid="team-members">
      <div>
        <h2 className="text-sm font-semibold">Team members</h2>
        <p className="text-xs text-muted-foreground">
          The register of this board&apos;s knowledge base. Work items store the member id; the GitHub login lives only here,
          so erasing a member removes it from the current register in one step.
          {q.data?.me ? <> You are <span className="font-medium text-foreground">{ms.find((m) => m.member_id === q.data?.me)?.github_login ?? q.data.me}</span> on this board.</> : " Verify yourself to have your changes attributed to you."}
        </p>
      </div>
      {q.data?.error && <p role="alert" className="text-xs text-destructive">The register is invalid: {q.data.error}</p>}
      <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); if (login.trim()) add.mutate(); }}>
        <label className="space-y-1 text-xs text-muted-foreground"><span>GitHub login</span>
          <input aria-label="GitHub login" className={inputCls} value={login} maxLength={39} onChange={(e) => setLogin(e.target.value)} placeholder="octocat" /></label>
        <label className="space-y-1 text-xs text-muted-foreground"><span>Name (optional)</span>
          <input aria-label="Display name" className={inputCls} value={name} maxLength={80} onChange={(e) => setName(e.target.value)} /></label>
        <label className="space-y-1 text-xs text-muted-foreground"><span>Kind</span>
          <select aria-label="Member kind" className={inputCls} value={kind} onChange={(e) => setKind(e.target.value as "human" | "agent")}>
            <option value="human">Human</option><option value="agent">Agent</option>
          </select></label>
        <Button type="submit" size="sm" disabled={!login.trim() || add.isPending || !csrf}><UserPlus className="mr-1 h-3.5 w-3.5" />Add member</Button>
      </form>
      {err && <p role="alert" className="text-xs text-destructive" data-testid="team-error">{err}</p>}
      {q.isLoading && <p className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />Loading…</p>}
      {q.isError && <p role="alert" className="text-sm text-destructive" data-testid="team-members-error">{errText(q.error)}</p>}
      {ms.length > 0 && (
        <table className="w-full text-sm">
          <thead><tr className="border-b text-left text-xs text-muted-foreground">
            <th className="py-1.5 pr-2 font-medium">Member</th><th className="py-1.5 pr-2 font-medium">GitHub</th>
            <th className="py-1.5 pr-2 font-medium">State</th><th className="py-1.5 font-medium" /></tr></thead>
          <tbody>
            {ms.map((m) => (
              <tr key={m.member_id} className="border-b last:border-0" data-testid="team-member-row">
                <td className="py-1.5 pr-2 tabular-nums text-muted-foreground">{m.member_id}</td>
                <td className="py-1.5 pr-2">{m.erased ? <span className="text-muted-foreground">former member</span>
                  : <>{m.github_login}{m.display_name && <span className="text-muted-foreground"> · {m.display_name}</span>}{m.kind === "agent" && <span className="text-muted-foreground"> (agent)</span>}</>}</td>
                <td className="py-1.5 pr-2 text-xs">
                  {m.erased ? "erased" : !m.active ? "inactive" : m.verified ? <span className="inline-flex items-center gap-1 text-emerald-700 dark:text-emerald-400"
                    title="Verified with a GitHub token in a console, or marked verified by hand (kb member verify) by someone with write access to this knowledge base"><BadgeCheck className="h-3.5 w-3.5" />verified</span> : "not verified"}
                  {q.data?.me === m.member_id && <span className="ml-1 rounded bg-muted px-1">you</span>}
                </td>
                <td className="py-1.5 text-right">
                  {!m.erased && (
                    <div className="inline-flex gap-1">
                      {m.active && m.kind === "human" && (
                        <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => { setVerifyFor(m); setToken(""); setErr(null); setVerifyErr(null); }}>
                          <ShieldCheck className="mr-1 h-3 w-3" />{m.verified ? "Re-verify" : "Verify it's me"}</Button>
                      )}
                      {m.verified && (
                        <Button size="sm" variant="ghost" className="h-7 text-xs" disabled={change.isPending}
                          title="Remove the verification: this console stops attributing its changes to this member"
                          onClick={() => change.mutate({ id: m.member_id, change: "unverify" })}>Unverify</Button>
                      )}
                      <Button size="sm" variant="ghost" className="h-7 text-xs" disabled={change.isPending}
                        onClick={() => change.mutate({ id: m.member_id, change: m.active ? "deactivate" : "activate" })}>{m.active ? "Deactivate" : "Activate"}</Button>
                      <Button size="sm" variant="ghost" className="h-7 text-xs text-destructive" disabled={change.isPending} aria-label={`Erase ${m.github_login}`}
                        onClick={() => void askConfirm(`Erase ${m.github_login}? The login and name leave the current register; work items keep the id and read "former member". The register's own git history still holds the login until that file's history is rewritten. This cannot be undone.`, { ok: "Erase" }).then((yes) => yes && change.mutate({ id: m.member_id, change: "erase" }))}>
                        <Trash2 className="h-3 w-3" /></Button>
                    </div>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <Dialog open={verifyFor !== null} onOpenChange={(v) => { if (!v) { setVerifyFor(null); setToken(""); } }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Verify {verifyFor?.github_login}</DialogTitle>
            <DialogDescription>
              Paste a GitHub personal access token of this account (no scopes needed). The console asks GitHub once who the token
              belongs to and forgets it - it is never stored or logged. Afterwards your changes on this board are attributed to {verifyFor?.github_login}.
            </DialogDescription>
          </DialogHeader>
          <form onSubmit={(e) => { e.preventDefault(); if (verifyFor && token) verify.mutate({ id: verifyFor.member_id, token }); }} className="space-y-3">
            <input type="password" autoComplete="off" aria-label="GitHub token" className={inputCls} value={token} onChange={(e) => setToken(e.target.value)} />
            {verifyErr && <p role="alert" className="text-xs text-destructive" data-testid="team-verify-error">{verifyErr}</p>}
            <div className="flex justify-end gap-2">
              <Button type="button" variant="outline" onClick={() => { setVerifyFor(null); setToken(""); }}>Cancel</Button>
              <Button type="submit" disabled={!token || verify.isPending}>{verify.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : "Verify"}</Button>
            </div>
          </form>
        </DialogContent>
      </Dialog>
    </section>
  );
}
