/** Per-child PIN entry (protected person) and the parent's Children tab. */
import * as React from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { ScheduleEditor } from "@/components/child-safety-schedule";
import { Notice, field, msg } from "@/components/child-safety-ui";
import * as cs from "@/lib/api/child-safety";
import { CHILDREN_TEXT } from "@/lib/child-safety-children-text";
import { TEXT, type Lang } from "@/lib/child-safety-text";

const PROFILES: cs.Profile[] = ["child_6_9", "teen_10_15", "novice"];

/** Shown to everybody once children exist: type a PIN to start, or leave when done. */
export function ChildEntry({ st, csrf, lang, refresh }: { st: cs.Status; csrf: string; lang: Lang; refresh: () => void }) {
  const c = CHILDREN_TEXT[lang];
  const [pin, setPin] = React.useState("");
  const enter = useMutation({ mutationFn: () => cs.enterChild(pin, csrf), onSuccess: () => { setPin(""); refresh(); } });
  const leave = useMutation({ mutationFn: () => cs.leaveChild(csrf), onSuccess: refresh });
  if (!st.has_children) return null;
  if (st.active_child) {
    return (
      <Card className="flex items-center justify-between gap-2 p-4" data-testid="child-active">
        <span className="font-medium">{c.hello(st.active_child.name)}</span>
        <Button size="sm" variant="outline" disabled={leave.isPending} onClick={() => leave.mutate()}>{c.imDone}</Button>
      </Card>
    );
  }
  const locked = (st.pin_locked_s ?? 0) > 0;
  return (
    <Card className="flex flex-col gap-2 p-4" data-testid="child-entry">
      <h3 className="font-medium">{c.enterTitle}</h3>
      <form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); if (pin && !locked) enter.mutate(); }}>
        <Input type="password" inputMode="numeric" autoComplete="off" data-lpignore="true" data-1p-ignore="true" className="w-36"
          value={pin} maxLength={8} onChange={(e) => setPin(e.target.value.replace(/\D/g, ""))} aria-label={c.pin} placeholder={c.pin} />
        <Button type="submit" disabled={!pin || locked || enter.isPending}>{c.start}</Button>
      </form>
      {locked && <Notice kind="info">{c.tryLater(st.pin_locked_s ?? 0)}</Notice>}
      {enter.isError && <Notice kind="error">{/wrong PIN/i.test(msg(enter.error)) ? c.wrongPin : msg(enter.error)}</Notice>}
      <p className="text-xs text-muted-foreground">{c.fallback}</p>
    </Card>
  );
}

function ChildRow({ child, token, csrf, lang, guard, reload }: {
  child: cs.Child; token: string; csrf: string; lang: Lang; guard: (e: unknown) => void; reload: () => void;
}) {
  const c = CHILDREN_TEXT[lang];
  const t = TEXT[lang];
  const [pin, setPin] = React.useState<string | null>(null);
  const [editing, setEditing] = React.useState(false);
  const reveal = useMutation({ mutationFn: () => cs.revealPin(child.id, token, csrf), onSuccess: (r) => setPin(r.pin), onError: guard });
  const renew = useMutation({ mutationFn: () => cs.setPin(child.id, null, token, csrf), onSuccess: (r) => setPin(r.pin), onError: guard });
  const prof = useMutation({ mutationFn: (p: cs.Profile) => cs.updateChild(child.id, { profile: p }, token, csrf), onSuccess: reload, onError: guard });
  const del = useMutation({ mutationFn: () => cs.removeChild(child.id, token, csrf), onSuccess: reload, onError: guard });
  return (
    <li className="flex flex-col gap-2 rounded-md border border-border p-3" data-testid="child-row">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{child.name}</span>
        {child.active && <span className="text-xs text-muted-foreground">{c.active}</span>}
        <select className={`${field} ml-auto`} value={child.profile} aria-label={`${c.profile} ${child.name}`}
          onChange={(e) => prof.mutate(e.target.value as cs.Profile)}>
          {PROFILES.map((p) => <option key={p} value={p}>{t.profile[p].name}</option>)}
        </select>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {pin === null
          ? <Button size="sm" variant="outline" disabled={reveal.isPending} onClick={() => reveal.mutate()}>{c.showPin}</Button>
          : <>
              <span data-testid="pin-shown" className="rounded bg-muted px-2 py-1 font-mono text-sm">{c.pinShown}: {pin}</span>
              <Button size="sm" variant="ghost" onClick={() => setPin(null)}>{c.hidePin}</Button>
            </>}
        <Button size="sm" variant="outline" disabled={renew.isPending} onClick={() => renew.mutate()}>{c.newPin}</Button>
        <Button size="sm" variant="outline" onClick={() => setEditing((v) => !v)}>{editing ? c.closeSchedule : c.editSchedule}</Button>
        <Button size="sm" variant="ghost" disabled={del.isPending}
          onClick={() => { if (window.confirm(c.confirmRemove(child.name))) del.mutate(); }}>{c.remove}</Button>
      </div>
      {editing && (
        <div data-testid="child-schedule">
          <h4 className="mb-1 text-sm font-medium">{c.forChild(child.name)}</h4>
          <ScheduleEditor lang={lang} schedule={child.schedule} timezone={child.timezone} guard={guard} onSaved={reload}
            save={(schedule, timezone) => cs.updateChild(child.id, { schedule, timezone }, token, csrf)} />
        </div>
      )}
    </li>
  );
}

export function ChildrenTab({ token, csrf, lang, guard, refresh }: {
  token: string; csrf: string; lang: Lang; guard: (e: unknown) => void; refresh: () => void;
}) {
  const c = CHILDREN_TEXT[lang];
  const t = TEXT[lang];
  const q = useQuery({ queryKey: ["child-safety", "children"], queryFn: () => cs.getChildren(token) });
  const [name, setName] = React.useState("");
  const [profile, setProfile] = React.useState<cs.Profile>("child_6_9");
  const [made, setMade] = React.useState<{ name: string; pin: string } | null>(null);
  const reload = () => { void q.refetch(); refresh(); };
  const add = useMutation({
    mutationFn: () => cs.addChild(name.trim(), profile, token, csrf),
    onSuccess: (r) => { setMade({ name: r.name, pin: r.pin }); setName(""); reload(); }, onError: guard,
  });
  const kids = q.data?.children ?? [];
  const full = q.data ? kids.length >= q.data.max : false;
  return (
    <div className="flex flex-col gap-4" data-testid="children-tab">
      <p className="text-sm text-muted-foreground">{c.intro}</p>
      {kids.length === 0 && q.data && <p className="text-sm text-muted-foreground">{c.none}</p>}
      <ul className="flex flex-col gap-2">
        {kids.map((k) => <ChildRow key={k.id} child={k} token={token} csrf={csrf} lang={lang} guard={guard} reload={reload} />)}
      </ul>
      <Card className="flex flex-col gap-2 p-3">
        <div className="flex flex-wrap items-center gap-2">
          <Input className="w-44" value={name} maxLength={40} onChange={(e) => setName(e.target.value)} aria-label={c.name} placeholder={c.name} />
          <select className={field} value={profile} aria-label={c.profile} onChange={(e) => setProfile(e.target.value as cs.Profile)}>
            {PROFILES.map((p) => <option key={p} value={p}>{t.profile[p].name}</option>)}
          </select>
          <Button size="sm" disabled={!name.trim() || full || add.isPending} onClick={() => add.mutate()}>{c.add}</Button>
        </div>
        {full && <Notice kind="info">{c.max}</Notice>}
        {add.isError && <Notice kind="error">{msg(add.error)}</Notice>}
        {made && <Notice kind="ok"><span data-testid="child-added">{c.added(made.name, made.pin)}</span> {c.handOver}</Notice>}
      </Card>
      <p className="text-xs text-muted-foreground">{c.pinNote}</p>
    </div>
  );
}
