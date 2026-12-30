/**
 * Child Safety - the sidebar page of the Marketplace plugin `child_safety`.
 *
 * Two audiences share this page and this browser session: the protected person sees what is open and when; a
 * parent logs in with the parent password (the server issues a short-lived token, held only in this component's
 * memory) to change anything. The server enforces that - nothing here is a security boundary.
 */
import * as React from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Clock, Loader2, Lock, LockOpen, ShieldCheck } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useAuth } from "@/lib/auth";
import * as cs from "@/lib/api/child-safety";
import {
  DAYS, DAY_LABEL, MAX_WINDOWS, accessText, copyDay, countdown, passwordProblem, scheduleProblem, targetLabel,
} from "@/lib/child-safety";
import { cn } from "@/lib/utils";

const PROFILE_TEXT: Record<cs.Profile, { name: string; text: string }> = {
  child_6_9: { name: "Young child (6-9)", text: "Conversation only. Files, internet, commands and other systems are blocked unless you release them." },
  teen_10_15: { name: "Teenager (10-15)", text: "Most things work. Commands, sending to other systems, databases and automations are blocked; personal data and risky contacts are filtered." },
  novice: { name: "Beginner / adult", text: "Everything works. Destructive commands, passwords in chat and payment scams are stopped." },
};
const label = "text-xs font-medium text-muted-foreground";
const field = "rounded-md border border-border bg-card px-2 py-1 text-sm";

function Notice({ kind, children }: { kind: "error" | "ok" | "info"; children: React.ReactNode }) {
  return (
    <div role={kind === "error" ? "alert" : "status"} className={cn("rounded-md border px-3 py-2 text-sm",
      kind === "error" && "border-destructive/50 bg-destructive/10 text-destructive",
      kind === "ok" && "border-emerald-500/40 bg-emerald-500/10",
      kind === "info" && "border-border bg-muted/40")}>
      {children}
    </div>
  );
}

const msg = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function ChildSafetyPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [token, setToken] = React.useState<string | null>(null);
  const [recovery, setRecovery] = React.useState<string | null>(null);   // shown once, until acknowledged
  const status = useQuery({ queryKey: ["child-safety", "status"], queryFn: cs.getStatus, refetchInterval: 15_000 });
  const refresh = React.useCallback(() => qc.invalidateQueries({ queryKey: ["child-safety"] }), [qc]);
  // a 401 from a parent call means the token ran out: go back to the login
  const guard = React.useCallback((e: unknown) => {
    if (/parent login required/i.test(msg(e))) setToken(null);
  }, []);

  if (status.isLoading) return <div className="p-6"><Loader2 className="h-5 w-5 animate-spin" aria-label="Loading" /></div>;
  if (status.isError || !status.data) {
    return <div className="p-6"><Notice kind="error">Could not load Child Safety: {msg(status.error)}</Notice></div>;
  }
  const st = status.data;

  return (
    <div className="mx-auto flex max-w-3xl flex-col gap-4 p-4 md:p-6" data-testid="child-safety-page">
      <header className="flex items-center gap-3">
        <ShieldCheck className="h-6 w-6 text-accent" aria-hidden />
        <h1 className="text-xl font-semibold">Child Safety</h1>
        {st.configured && (
          <Badge variant={st.access.allowed ? "ok" : "danger"} data-testid="access-badge">
            {st.access.allowed ? "Open" : "Closed"}
          </Badge>
        )}
      </header>

      {recovery && <RecoveryNotice code={recovery} onDone={() => setRecovery(null)} />}

      {!st.configured ? (
        <Setup csrf={csrf} onDone={(r) => { setToken(r.parent_token); setRecovery(r.recovery_code); refresh(); }} />
      ) : (
        <>
          <StatusCard st={st} />
          {token ? (
            <ParentArea st={st} token={token} csrf={csrf} refresh={refresh} guard={guard}
              onLogout={() => { void cs.logout(token, csrf).catch(() => undefined); setToken(null); }}
              onRecovered={(r) => { setToken(r.parent_token); setRecovery(r.recovery_code); }} />
          ) : (
            <ParentLogin csrf={csrf} locked={st.login_locked_s} onToken={(t) => { setToken(t); refresh(); }}
              onRecovered={(r) => { setToken(r.parent_token); setRecovery(r.recovery_code); refresh(); }} />
          )}
        </>
      )}
    </div>
  );
}

function RecoveryNotice({ code, onDone }: { code: string; onDone: () => void }) {
  const [ack, setAck] = React.useState(false);
  return (
    <Card className="border-amber-500/50 p-4" data-testid="recovery-notice">
      <h2 className="mb-1 font-medium">Your recovery code - shown only once</h2>
      <p className="mb-2 text-sm text-muted-foreground">
        If you forget the parent password, this code is the only way to reset it. Write it down and keep it away
        from the child.
      </p>
      <code className="mb-3 block select-all rounded bg-muted px-3 py-2 text-lg tracking-widest">{code}</code>
      <label className="mb-3 flex items-center gap-2 text-sm">
        <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
        I have saved the recovery code
      </label>
      <Button size="sm" disabled={!ack} onClick={onDone}>Continue</Button>
    </Card>
  );
}

function StatusCard({ st }: { st: cs.Status }) {
  return (
    <Card className="p-4" data-testid="status-card">
      <div className="flex flex-wrap items-center gap-2">
        {st.access.allowed ? <LockOpen className="h-5 w-5" aria-hidden /> : <Lock className="h-5 w-5" aria-hidden />}
        <span className="font-medium" data-testid="access-text">{accessText(st.access)}</span>
      </div>
      <p className="mt-1 text-sm text-muted-foreground">
        Profile: {PROFILE_TEXT[st.profile].name}. {st.enabled ? "" : "Protection is switched off."}
      </p>
      {st.enabled && DAYS.some((d) => st.schedule[d].length > 0) && (
        <ul className="mt-3 grid gap-1 text-sm sm:grid-cols-2">
          {DAYS.map((d) => (
            <li key={d} className="flex justify-between gap-2 border-b border-border/50 py-0.5">
              <span>{DAY_LABEL[d]}</span>
              <span className="text-muted-foreground">
                {st.schedule[d].length ? st.schedule[d].map(([a, b]) => `${a}-${b}`).join(", ") : "closed"}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function Setup({ csrf, onDone }: { csrf: string; onDone: (r: { recovery_code: string; parent_token: string }) => void }) {
  const [pw, setPw] = React.useState("");
  const [pw2, setPw2] = React.useState("");
  const [profile, setProfile] = React.useState<cs.Profile>("child_6_9");
  const problem = passwordProblem(pw, pw2);
  const m = useMutation({ mutationFn: () => cs.setup(pw, profile, csrf), onSuccess: onDone });
  return (
    <Card className="flex flex-col gap-3 p-4" data-testid="setup-card">
      <h2 className="font-medium">Set up protection</h2>
      <Notice kind="info">
        Set this up yourself before you hand the device over: whoever completes this step is the parent. The
        password stays on this machine and is stored only as a salted hash.
      </Notice>
      <div className="grid gap-1">
        <span className={label}>Profile</span>
        {(Object.keys(PROFILE_TEXT) as cs.Profile[]).map((p) => (
          <label key={p} className="flex items-start gap-2 text-sm">
            <input type="radio" name="profile" checked={profile === p} onChange={() => setProfile(p)} className="mt-1" />
            <span><b>{PROFILE_TEXT[p].name}</b> - {PROFILE_TEXT[p].text}</span>
          </label>
        ))}
      </div>
      <label className="grid gap-1"><span className={label}>Parent password</span>
        <Input type="password" autoComplete="new-password" value={pw} onChange={(e) => setPw(e.target.value)} aria-label="Parent password" />
      </label>
      <label className="grid gap-1"><span className={label}>Repeat password</span>
        <Input type="password" autoComplete="new-password" value={pw2} onChange={(e) => setPw2(e.target.value)} aria-label="Repeat password" />
      </label>
      {pw !== "" && problem && <Notice kind="error">{problem}</Notice>}
      {m.isError && <Notice kind="error">{msg(m.error)}</Notice>}
      <Button disabled={problem !== null || m.isPending} onClick={() => m.mutate()}>
        {m.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}Turn on protection
      </Button>
    </Card>
  );
}

function ParentLogin(props: {
  csrf: string; locked: number; onToken: (t: string) => void;
  onRecovered: (r: { recovery_code: string; parent_token: string }) => void;
}) {
  const [pw, setPw] = React.useState("");
  const [forgot, setForgot] = React.useState(false);
  const [code, setCode] = React.useState("");
  const [np, setNp] = React.useState("");
  const [wait, setWait] = React.useState(props.locked);
  React.useEffect(() => { setWait(props.locked); }, [props.locked]);
  React.useEffect(() => {
    if (wait <= 0) return;
    const t = setInterval(() => setWait((w) => Math.max(0, w - 1)), 1000);
    return () => clearInterval(t);
  }, [wait > 0]); // eslint-disable-line react-hooks/exhaustive-deps
  const login = useMutation({ mutationFn: () => cs.login(pw, props.csrf), onSuccess: (r) => props.onToken(r.parent_token) });
  const rec = useMutation({ mutationFn: () => cs.recover(code, np, props.csrf), onSuccess: props.onRecovered });
  const npProblem = passwordProblem(np);
  return (
    <Card className="flex flex-col gap-3 p-4" data-testid="parent-login">
      <h2 className="font-medium">Parent area</h2>
      {wait > 0 && <Notice kind="error">Too many attempts. Try again in {countdown(wait)}.</Notice>}
      {!forgot ? (
        <form className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); if (pw && wait <= 0) login.mutate(); }}>
          <label className="grid gap-1"><span className={label}>Parent password</span>
            <Input type="password" autoComplete="current-password" value={pw} onChange={(e) => setPw(e.target.value)} aria-label="Parent password" />
          </label>
          {login.isError && <Notice kind="error">{msg(login.error)}</Notice>}
          <div className="flex gap-2">
            <Button type="submit" disabled={!pw || wait > 0 || login.isPending}>Log in</Button>
            <Button type="button" variant="ghost" onClick={() => setForgot(true)}>Forgot password</Button>
          </div>
        </form>
      ) : (
        <form className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); if (!npProblem && code && wait <= 0) rec.mutate(); }}>
          <label className="grid gap-1"><span className={label}>Recovery code</span>
            <Input value={code} onChange={(e) => setCode(e.target.value)} autoComplete="off" aria-label="Recovery code" />
          </label>
          <label className="grid gap-1"><span className={label}>New parent password</span>
            <Input type="password" autoComplete="new-password" value={np} onChange={(e) => setNp(e.target.value)} aria-label="New parent password" />
          </label>
          {np !== "" && npProblem && <Notice kind="error">{npProblem}</Notice>}
          {rec.isError && <Notice kind="error">{msg(rec.error)}</Notice>}
          <div className="flex gap-2">
            <Button type="submit" disabled={!code || !!npProblem || wait > 0 || rec.isPending}>Reset password</Button>
            <Button type="button" variant="ghost" onClick={() => setForgot(false)}>Back</Button>
          </div>
        </form>
      )}
    </Card>
  );
}

const TABS = ["Access", "Schedule", "Requests", "Settings"] as const;
type Tab = (typeof TABS)[number];

function ParentArea(props: {
  st: cs.Status; token: string; csrf: string; refresh: () => void; guard: (e: unknown) => void;
  onLogout: () => void; onRecovered: (r: { recovery_code: string; parent_token: string }) => void;
}) {
  const [tab, setTab] = React.useState<Tab>("Access");
  const reqs = useQuery({
    queryKey: ["child-safety", "requests"], queryFn: () => cs.getRequests(props.token), refetchInterval: 10_000,
  });
  const pending = reqs.data?.requests.length ?? 0;
  React.useEffect(() => { if (reqs.isError) props.guard(reqs.error); }, [reqs.isError, reqs.error, props]);
  return (
    <Card className="p-4" data-testid="parent-area">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div role="tablist" className="flex gap-1 rounded-md bg-muted/40 p-1">
          {TABS.map((t) => (
            <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}
              className={cn("rounded px-3 py-1 text-sm", tab === t ? "bg-background font-medium shadow-sm" : "text-muted-foreground")}>
              {t}{t === "Requests" && pending > 0 ? ` (${pending})` : ""}
            </button>
          ))}
        </div>
        <Button size="sm" variant="outline" onClick={props.onLogout}>Log out of parent area</Button>
      </div>
      {tab === "Access" && <AccessTab {...props} />}
      {tab === "Schedule" && <ScheduleTab {...props} />}
      {tab === "Requests" && <RequestsTab {...props} data={reqs.data} reload={() => void reqs.refetch()} />}
      {tab === "Settings" && <SettingsTab {...props} />}
    </Card>
  );
}

type TabProps = Parameters<typeof ParentArea>[0];

function AccessTab({ st, token, csrf, refresh, guard }: TabProps) {
  const m = useMutation({
    mutationFn: (a: { action: "lock" | "unlock" | "clear"; minutes: number | null }) => cs.setAccess(a.action, a.minutes, token, csrf),
    onSuccess: refresh, onError: guard,
  });
  const cfg = useMutation({ mutationFn: (enabled: boolean) => cs.putConfig({ enabled }, token, csrf), onSuccess: refresh, onError: guard });
  const [mins, setMins] = React.useState(60);
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between">
        <div><div className="font-medium">Protection</div>
          <div className="text-sm text-muted-foreground">Switch everything below on or off.</div></div>
        <Switch checked={st.enabled} onCheckedChange={(v) => cfg.mutate(v)} aria-label="Protection on" disabled={cfg.isPending} />
      </div>
      <div className="grid gap-2">
        <span className={label}>Right now</span>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="destructive" size="sm" onClick={() => m.mutate({ action: "lock", minutes: null })} disabled={m.isPending}>
            <Lock className="mr-1 h-4 w-4" />Lock until I unlock
          </Button>
          <Button variant="outline" size="sm" onClick={() => m.mutate({ action: "lock", minutes: mins })} disabled={m.isPending}>
            Lock for {mins} min
          </Button>
          <Button size="sm" onClick={() => m.mutate({ action: "unlock", minutes: mins })} disabled={m.isPending}>
            <LockOpen className="mr-1 h-4 w-4" />Allow for {mins} min
          </Button>
          <Button variant="ghost" size="sm" onClick={() => m.mutate({ action: "clear", minutes: null })} disabled={m.isPending}>
            Back to the schedule
          </Button>
        </div>
        <label className="flex items-center gap-2 text-sm">
          <span className={label}>Duration</span>
          <select className={field} value={mins} onChange={(e) => setMins(Number(e.target.value))} aria-label="Duration in minutes">
            {[15, 30, 60, 120, 240, 720, 1440].map((v) => <option key={v} value={v}>{v >= 60 ? `${v / 60} h` : `${v} min`}</option>)}
          </select>
        </label>
        {m.isError && <Notice kind="error">{msg(m.error)}</Notice>}
        {st.lock.mode !== "none" && (
          <Notice kind="info">
            {st.lock.mode === "locked" ? "Locked" : "Released"} manually
            {st.lock.until ? ` until ${new Date(st.lock.until * 1000).toLocaleString()}` : " until you change it"}.
            The schedule is paused meanwhile.
          </Notice>
        )}
      </div>
    </div>
  );
}

function ScheduleTab({ st, token, csrf, refresh, guard }: TabProps) {
  const [sched, setSched] = React.useState<cs.Schedule>(() => structuredClone(st.schedule));
  const [tz, setTz] = React.useState(st.timezone);
  const problem = scheduleProblem(sched);
  const dirty = JSON.stringify(sched) !== JSON.stringify(st.schedule) || tz !== st.timezone;
  const save = useMutation({ mutationFn: () => cs.putConfig({ schedule: sched, timezone: tz }, token, csrf), onSuccess: refresh, onError: guard });
  const none = DAYS.every((d) => sched[d].length === 0);
  const setWin = (d: cs.Day, i: number, k: 0 | 1, v: string) =>
    setSched((s) => ({ ...s, [d]: s[d].map((w, j) => (j === i ? (k === 0 ? [v, w[1]] : [w[0], v]) : w) as [string, string]) }));
  return (
    <div className="flex flex-col gap-3">
      <Notice kind="info">
        {none ? "No times set - usage is not limited by the clock." :
          "Outside the listed times the system is closed. A day with no time is closed all day."}
      </Notice>
      {DAYS.map((d) => (
        <div key={d} className="flex flex-wrap items-center gap-2 border-b border-border/50 pb-2" data-testid={`day-${d}`}>
          <span className="w-24 text-sm font-medium">{DAY_LABEL[d]}</span>
          <div className="flex flex-1 flex-wrap items-center gap-2">
            {sched[d].map(([a, b], i) => (
              <span key={i} className="flex items-center gap-1">
                <input type="time" className={field} value={a} aria-label={`${DAY_LABEL[d]} start ${i + 1}`} onChange={(e) => setWin(d, i, 0, e.target.value)} />
                <span>-</span>
                <input type="time" className={field} value={b === "24:00" ? "23:59" : b} aria-label={`${DAY_LABEL[d]} end ${i + 1}`} onChange={(e) => setWin(d, i, 1, e.target.value)} />
                <Button size="sm" variant="ghost" aria-label={`Remove window ${i + 1} on ${DAY_LABEL[d]}`}
                  onClick={() => setSched((s) => ({ ...s, [d]: s[d].filter((_, j) => j !== i) }))}>x</Button>
              </span>
            ))}
            {sched[d].length === 0 && <span className="text-sm text-muted-foreground">closed</span>}
          </div>
          <Button size="sm" variant="outline" disabled={sched[d].length >= MAX_WINDOWS}
            onClick={() => setSched((s) => ({ ...s, [d]: [...s[d], ["15:00", "18:00"]] }))}>
            <Clock className="mr-1 h-3 w-3" />Add
          </Button>
        </div>
      ))}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" onClick={() => setSched((s) => copyDay(s, "mon", ["tue", "wed", "thu", "fri"]))}>Copy Monday to weekdays</Button>
        <Button size="sm" variant="outline" onClick={() => setSched(structuredClone(cs_empty))}>Clear all</Button>
        <label className="ml-auto flex items-center gap-2 text-sm"><span className={label}>Time zone</span>
          <Input className="h-8 w-44" value={tz} onChange={(e) => setTz(e.target.value)} aria-label="Time zone" placeholder="local or Europe/Berlin" />
        </label>
      </div>
      {problem && <Notice kind="error">{problem}</Notice>}
      {save.isError && <Notice kind="error">{msg(save.error)}</Notice>}
      {save.isSuccess && !dirty && <Notice kind="ok">Saved.</Notice>}
      <Button disabled={!dirty || problem !== null || save.isPending} onClick={() => save.mutate()}>Save schedule</Button>
    </div>
  );
}
const cs_empty: cs.Schedule = { mon: [], tue: [], wed: [], thu: [], fri: [], sat: [], sun: [] };

function RequestsTab({ token, csrf, guard, data, reload }: TabProps & { data?: cs.Requests; reload: () => void }) {
  const [mins, setMins] = React.useState(30);
  const act = useMutation({
    mutationFn: (a: { id: string; kind: "approve" | "deny" | "revoke" }) =>
      a.kind === "approve" ? cs.approve(a.id, mins, token, csrf) : a.kind === "deny" ? cs.deny(a.id, token, csrf) : cs.revokeGrant(a.id, token, csrf),
    onSuccess: reload, onError: guard,
  });
  return (
    <div className="flex flex-col gap-4">
      <div>
        <h3 className="mb-1 font-medium">Waiting for you</h3>
        {(data?.requests.length ?? 0) === 0 && <p className="text-sm text-muted-foreground">Nothing was blocked that needs a decision.</p>}
        <ul className="flex flex-col gap-2">
          {data?.requests.map((r) => (
            <li key={r.id} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-2" data-testid="request-row">
              <div><div className="text-sm font-medium">{targetLabel(r.kind, r.target)}</div>
                <div className="text-xs text-muted-foreground">Blocked {new Date(r.ts * 1000).toLocaleString()}</div></div>
              <div className="flex items-center gap-2">
                <select className={field} value={mins} onChange={(e) => setMins(Number(e.target.value))} aria-label="Release for">
                  {[15, 30, 60, 120, 480, 1440].map((v) => <option key={v} value={v}>{v >= 60 ? `${v / 60} h` : `${v} min`}</option>)}
                </select>
                <Button size="sm" disabled={act.isPending} onClick={() => act.mutate({ id: r.id, kind: "approve" })}>Release</Button>
                <Button size="sm" variant="outline" disabled={act.isPending} onClick={() => act.mutate({ id: r.id, kind: "deny" })}>Keep blocked</Button>
              </div>
            </li>
          ))}
        </ul>
      </div>
      <div>
        <h3 className="mb-1 font-medium">Released right now</h3>
        {(data?.grants.length ?? 0) === 0 && <p className="text-sm text-muted-foreground">No active releases.</p>}
        <ul className="flex flex-col gap-1">
          {data?.grants.map((g) => (
            <li key={g.id} className="flex items-center justify-between text-sm">
              <span>{targetLabel(g.kind, g.target)} until {new Date(g.until * 1000).toLocaleTimeString()}</span>
              <Button size="sm" variant="ghost" onClick={() => act.mutate({ id: g.id, kind: "revoke" })}>End now</Button>
            </li>
          ))}
        </ul>
      </div>
      {act.isError && <Notice kind="error">{msg(act.error)}</Notice>}
      <p className="text-xs text-muted-foreground">
        Self-harm and grooming protections can never be released. The system records what was blocked (the kind
        of thing and when), never what was written.
      </p>
    </div>
  );
}

function SettingsTab({ st, token, csrf, refresh, guard, onLogout }: TabProps) {
  const [profile, setProfile] = React.useState<cs.Profile>(st.profile);
  const [oldPw, setOldPw] = React.useState("");
  const [newPw, setNewPw] = React.useState("");
  const [newPw2, setNewPw2] = React.useState("");
  const prof = useMutation({ mutationFn: () => cs.putConfig({ profile }, token, csrf), onSuccess: refresh, onError: guard });
  const problem = passwordProblem(newPw, newPw2);
  const pw = useMutation({ mutationFn: () => cs.changePassword(oldPw, newPw, token, csrf), onSuccess: onLogout, onError: guard });
  return (
    <div className="flex flex-col gap-6">
      <section className="flex flex-col gap-2">
        <h3 className="font-medium">Profile</h3>
        {(Object.keys(PROFILE_TEXT) as cs.Profile[]).map((p) => (
          <label key={p} className="flex items-start gap-2 text-sm">
            <input type="radio" name="profile2" checked={profile === p} onChange={() => setProfile(p)} className="mt-1" />
            <span><b>{PROFILE_TEXT[p].name}</b> - {PROFILE_TEXT[p].text}</span>
          </label>
        ))}
        {prof.isError && <Notice kind="error">{msg(prof.error)}</Notice>}
        <div><Button size="sm" disabled={profile === st.profile || prof.isPending} onClick={() => prof.mutate()}>Save profile</Button></div>
      </section>
      <section className="flex flex-col gap-2">
        <h3 className="font-medium">Change parent password</h3>
        <Input type="password" autoComplete="current-password" placeholder="Current password" value={oldPw} onChange={(e) => setOldPw(e.target.value)} aria-label="Current password" />
        <Input type="password" autoComplete="new-password" placeholder="New password" value={newPw} onChange={(e) => setNewPw(e.target.value)} aria-label="New password" />
        <Input type="password" autoComplete="new-password" placeholder="Repeat new password" value={newPw2} onChange={(e) => setNewPw2(e.target.value)} aria-label="Repeat new password" />
        {newPw !== "" && problem && <Notice kind="error">{problem}</Notice>}
        {pw.isError && <Notice kind="error">{msg(pw.error)}</Notice>}
        <div><Button size="sm" disabled={!oldPw || !!problem || pw.isPending} onClick={() => pw.mutate()}>Change password</Button></div>
        <p className="text-xs text-muted-foreground">You are logged out of the parent area afterwards.</p>
      </section>
    </div>
  );
}
