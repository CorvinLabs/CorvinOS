/**
 * The composer and the release card. The person and the agent change the same draft; sending needs the card,
 * which is bound to the version it shows.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { FolderOpen, Image as ImageIcon, Loader2, Paperclip, PenLine, Send, Sparkles, Trash2, X } from "lucide-react";
import { FilePicker } from "@/components/office/FilePicker";
import { Button } from "@/components/ui/button";
import * as mail from "@/lib/api/mail";
import { askConfirm } from "@/lib/dialogs";
import { cn } from "@/lib/utils";
import { Modal } from "./Modal";
import { SketchPad } from "./SketchPad";

const field = "w-full rounded-md border border-border bg-card px-2 py-1.5 text-sm";
const join = (list: string[]) => list.join(", ");
interface Form { to: string; cc: string; bcc: string; subject: string; body: string; account_id: string }
const formOf = (d: mail.Draft): Form => ({ to: join(d.to), cc: join(d.cc), bcc: join(d.bcc), subject: d.subject, body: d.body, account_id: d.account_id });
type Key = keyof Form;
const RECIPIENTS: Key[] = ["to", "cc", "bcc"];
const ADDRESS = /^(?:[^<>]*<)?[^\s@<>,;]+@[^\s@<>,;]+>?$/;
const invalidAddress = (value: string) => value.split(/[,;]/).map((v) => v.trim()).find((v) => v && !ADDRESS.test(v));
/** What was typed and is not on the server yet survives leaving the composer. */
const unsaved = new Map<string, { form: Form; dirty: Set<Key>; seen: Form | null }>();

const size = (bytes: number) => bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
const EVERY: Record<string, string> = { DAILY: "day", WEEKLY: "week", MONTHLY: "month", YEARLY: "year" };
/** A repeating invitation says so; a rule that is more than "every week" is shown in full. */
function repeats(ev: { repeats: string; extra_days: number }) {
  const plain = /^FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)$/.exec(ev.repeats);
  return [plain ? `Repeats every ${EVERY[plain[1]]}, without an end` : ev.repeats && `Repeats: ${ev.repeats}`, ev.extra_days ? `${ev.extra_days} more date(s)` : ""].filter(Boolean).join(" · ");
}

/** When an invited event is: days for an all-day one (its end is the day after), else the reader's local time. */
function days(ev: { start: string; end: string; all_day: boolean }) {
  if (!ev.all_day) return `${new Date(ev.start).toLocaleString("en-GB")} – ${new Date(ev.end).toLocaleString("en-GB")}`;
  const show = (d: Date) => d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "long", year: "numeric" });
  const first = new Date(`${ev.start.slice(0, 10)}T12:00`);
  const last = new Date(`${(ev.end || ev.start).slice(0, 10)}T12:00`);
  if (ev.end.slice(0, 10) > ev.start.slice(0, 10)) last.setDate(last.getDate() - 1);
  return show(first) === show(last) ? `${show(first)} (all day)` : `${show(first)} – ${show(last)} (all day)`;
}

export function Compose({ draftId, accounts, csrf, onClose, onVersion }: {
  draftId: string;
  accounts: mail.Account[];
  csrf: string;
  onClose: (note?: string) => void;
  onVersion: (version: number) => void;
}) {
  const qc = useQueryClient();
  const query = useQuery({ queryKey: ["mail", "draft", draftId], queryFn: () => mail.getDraft(draftId), refetchInterval: 2500, retry: false });
  const draft = query.data;
  const [form, setForm] = React.useState<Form | null>(() => unsaved.get(draftId)?.form ?? null);
  const dirty = React.useRef<Set<Key>>(new Set(unsaved.get(draftId)?.dirty));
  const latest = React.useRef<Form | null>(unsaved.get(draftId)?.form ?? null);
  const seen = React.useRef<Form | null>(unsaved.get(draftId)?.seen ?? null); // the server's values as last read
  const collision = React.useRef(false);
  const [error, setError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  const [picking, setPicking] = React.useState<null | "attach" | "picture">(null);
  const [sketching, setSketching] = React.useState(false);
  const [card, setCard] = React.useState<mail.ReleaseCard | null>(null);
  const files = React.useRef<HTMLInputElement>(null);
  const current = React.useRef<mail.Draft | undefined>(undefined);

  const show = (next: Form) => { latest.current = next; setForm(next); };
  const keep = () => {
    if (dirty.current.size && latest.current) unsaved.set(draftId, { form: latest.current, dirty: new Set(dirty.current), seen: seen.current });
    else unsaved.delete(draftId);
  };
  /** Take over a version from the server. Fields being edited keep what was typed. */
  const take = (next: mail.Draft) => {
    if (current.current && next.version < current.current.version) return;
    current.current = next;
    onVersion(next.version);
    const server = formOf(next);
    const base = latest.current ?? server;
    const before = seen.current;
    const merged = { ...base };
    let collided = false;
    (Object.keys(server) as Key[]).forEach((key) => {
      if (dirty.current.has(key)) collided ||= !!before && server[key] !== before[key] && server[key] !== base[key];
      else if (!before || server[key] !== before[key]) (merged[key] as string) = server[key];
    });
    seen.current = server;
    show(merged);
    if (collided) collision.current = true;
    if (collided) setNotice("The draft was changed elsewhere while you were typing. Your text is kept - read it before you send.");
  };
  React.useEffect(() => { if (draft) take(draft); }, [draft]); // eslint-disable-line react-hooks/exhaustive-deps

  const put = async (next: mail.Draft) => {
    await qc.cancelQueries({ queryKey: ["mail", "draft", draftId] }); // a poll in flight would bring back the old one
    qc.setQueryData(["mail", "draft", draftId], next);
    take(next);
  };
  const fail = (e: unknown) => setError(mail.errorText(e));

  const queue = React.useRef<Promise<unknown>>(Promise.resolve());
  const save = React.useCallback(() => {
    queue.current = queue.current.then(async () => {
      for (let attempt = 0; attempt < 2; attempt++) {
        const form = latest.current;
        if (!dirty.current.size || !form || !current.current) return;
        const wrong = RECIPIENTS.filter((k) => dirty.current.has(k) && invalidAddress(form[k]));
        const keys = [...dirty.current].filter((k) => !wrong.includes(k));
        const problem = wrong.length ? `“${invalidAddress(form[wrong[0]])}” is not an e-mail address yet.` : null;
        if (!keys.length) { setError(problem); return; }
        try {
          const next = await mail.changeDraft(draftId, {
            ...Object.fromEntries(keys.map((k) => [k, form[k]])), base_version: current.current.version,
          }, csrf);
          keys.forEach((k) => { if (latest.current?.[k] === form[k]) dirty.current.delete(k); });
          // What the server made of our own input (trimmed, normalised) is not somebody else's change.
          const saved = formOf(next);
          if (seen.current) keys.forEach((k) => { (seen.current![k] as string) = saved[k]; });
          await put(next);
          keep();
          setError(problem);
          return;
        } catch (e) {
          if (attempt || !mail.errorText(e).includes("changed in the meantime")) throw e;
          await put(await mail.getDraft(draftId));
        }
      }
    }).catch(fail);
    return queue.current;
  }, [draftId, csrf]); // eslint-disable-line react-hooks/exhaustive-deps

  const change = (patch: Partial<Form>) => {
    if (!latest.current) return;
    (Object.keys(patch) as Key[]).forEach((k) => dirty.current.add(k));
    show({ ...latest.current, ...patch });
    keep();
  };
  React.useEffect(() => {
    if (!dirty.current.size) return;
    const timer = window.setTimeout(() => void save(), 900);
    return () => window.clearTimeout(timer);
  }, [form, save]);
  React.useEffect(() => () => { void save(); }, [save]); // leaving the composer saves what can be saved

  const close = async () => {
    await save();
    if (dirty.current.size && !(await askConfirm("Discard what could not be saved?", { ok: "Discard" }))) return;
    dirty.current.clear();
    keep();
    onClose();
  };

  const run = async (action: () => Promise<mail.Draft>) => {
    setBusy(true);
    try { await save(); await put(await action()); setError(null); } catch (e) { fail(e); } finally { setBusy(false); }
  };

  const review = async () => {
    setBusy(true);
    try {
      await save();
      if (dirty.current.size) return; // the save failed; its message is shown
      if (collision.current) { collision.current = false; return; } // read the notice, then check again
      setCard(await mail.releaseCard(draftId));
      setError(null);
      setNotice(null);
      collision.current = false;
    } catch (e) { fail(e); } finally { setBusy(false); }
  };
  const release = async () => {
    if (!card) return;
    setBusy(true);
    try {
      const done = await mail.sendDraft(draftId, card.version, card.digest, csrf);
      setCard(null);
      qc.removeQueries({ queryKey: ["mail", "draft", draftId] });
      for (const key of ["drafts", "messages"]) void qc.invalidateQueries({ queryKey: ["mail", key] });
      onClose(done.warning || `Sent to ${done.recipients} recipient${done.recipients === 1 ? "" : "s"}.`);
    } catch (e) { setCard(null); fail(e); void query.refetch(); } finally { setBusy(false); }
  };

  const gone = (query.error as { status?: number } | null)?.status === 404;
  if (gone) return <p className="p-4 text-sm text-muted-foreground">This draft no longer exists.</p>;
  if (query.isError && !draft) return <p role="alert" className="p-4 text-sm">{mail.errorText(query.error)}</p>;
  if (!draft || !form) return <p className="p-4 text-sm text-muted-foreground"><Loader2 className="inline h-4 w-4 animate-spin" /> Opening the draft…</p>;

  const line = (label: string, key: "to" | "cc" | "bcc" | "subject") => (
    <label className="flex items-center gap-2 text-xs">
      <span className="w-14 shrink-0 text-muted-foreground">{label}</span>
      <input aria-label={label} className={field} value={form[key]} onChange={(e) => change({ [key]: e.target.value })} onBlur={() => void save()} />
    </label>
  );

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-auto p-3" data-testid="compose">
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="accent" className="h-8 gap-1 px-3" disabled={busy} onClick={() => void review()}><Send className="h-3.5 w-3.5" /> Check and send</Button>
        <Button size="sm" variant="ghost" className="h-8 gap-1 px-2 text-xs" onClick={() => files.current?.click()}><Paperclip className="h-3.5 w-3.5" /> Attach</Button>
        <Button size="sm" variant="ghost" className="h-8 gap-1 px-2 text-xs" onClick={() => setPicking("attach")}><FolderOpen className="h-3.5 w-3.5" /> From Storage…</Button>
        <Button size="sm" variant="ghost" className="h-8 gap-1 px-2 text-xs" onClick={() => setPicking("picture")}><ImageIcon className="h-3.5 w-3.5" /> Picture in text…</Button>
        <Button size="sm" variant="ghost" className="h-8 gap-1 px-2 text-xs" onClick={() => setSketching(true)}><PenLine className="h-3.5 w-3.5" /> Draw</Button>
        <span className="flex-1" />
        <Button size="sm" variant="ghost" className="h-8 px-2 text-xs" onClick={() => void close()}>Close</Button>
        <Button size="sm" variant="ghost" aria-label="Delete draft" className="h-8 px-2" onClick={() => {
          void askConfirm("Delete this draft?", { ok: "Delete" }).then((yes) => {
            if (yes) mail.deleteDraft(draftId, csrf).then(() => { void qc.invalidateQueries({ queryKey: ["mail", "drafts"] }); onClose(); }, fail);
          });
        }}><Trash2 className="h-3.5 w-3.5" /></Button>
      </div>
      {draft.status === "ready" && (
        <p className="flex items-center gap-2 rounded-md border border-accent/50 bg-accent/10 px-3 py-1.5 text-xs">
          <Sparkles className="h-3.5 w-3.5 text-accent" /> The agent says this mail is ready. Check it, then send it yourself.
        </p>
      )}
      {draft.interrupted && (
        <p role="alert" className="rounded-md border border-amber-500/50 bg-amber-500/10 px-3 py-1.5 text-xs">
          Sending this mail was interrupted. It may already have gone out: look into Sent before you send it again.
        </p>
      )}
      {notice && <p role="status" className="rounded-md border border-amber-500/50 bg-amber-500/10 px-3 py-1.5 text-xs">{notice}</p>}
      {query.isError && <p role="alert" className="rounded-md border border-red-500/50 bg-red-500/10 px-3 py-1.5 text-xs">{mail.errorText(query.error)}</p>}
      {error && <p role="alert" className="rounded-md border border-red-500/50 bg-red-500/10 px-3 py-1.5 text-xs">{error}</p>}
      {accounts.length > 1 && (
        <label className="flex items-center gap-2 text-xs">
          <span className="w-14 shrink-0 text-muted-foreground">From</span>
          <select aria-label="From" className={field} disabled={!!draft.invite} title={draft.invite ? "An invitation names the account it was made with" : undefined} value={form.account_id} onChange={(e) => change({ account_id: e.target.value })}>
            {accounts.map((a) => <option key={a.account_id} value={a.account_id}>{a.email}</option>)}
          </select>
        </label>
      )}
      {line("To", "to")}
      {line("Cc", "cc")}
      {line("Bcc", "bcc")}
      {line("Subject", "subject")}
      <textarea aria-label="Message" className={cn(field, "min-h-56 flex-1 resize-none leading-relaxed")} value={form.body}
        onChange={(e) => change({ body: e.target.value })} onBlur={() => void save()} />
      {!!draft.attachments.length && (
        <ul className="flex flex-wrap gap-2">
          {draft.attachments.map((a) => (
            <li key={a.id} className="flex items-center gap-1 rounded-md border border-border bg-card px-2 py-1 text-xs">
              {a.inline ? <ImageIcon className="h-3 w-3" /> : <Paperclip className="h-3 w-3" />}
              {a.added_by === "agent" && <Sparkles aria-label="Added by the agent" className="h-3 w-3 text-accent" />}
              <a className="underline" href={mail.draftFileUrl(draftId, a.id)} download={a.name}>{a.name}</a>
              <span className="text-muted-foreground">{size(a.size)}{a.inline ? " · in the text" : ""}</span>
              <button aria-label={`Remove ${a.name}`} onClick={() => void run(() => mail.detach(draftId, a.id, csrf))}><X className="h-3 w-3" /></button>
            </li>
          ))}
        </ul>
      )}
      <input ref={files} type="file" multiple className="hidden" aria-label="Attach files" onChange={(e) => {
        const chosen = [...(e.target.files ?? [])];
        e.target.value = "";
        void (async () => { for (const f of chosen) await run(() => mail.upload(draftId, f, false, csrf)); })();
      }} />
      {picking && (
        <FilePicker title={picking === "attach" ? "Attach from Storage" : "Picture from Storage"}
          accept={(i) => picking === "attach" || i.kind === "drawing" || ["png", "jpg", "jpeg", "gif", "webp"].includes(i.extension)}
          onClose={() => setPicking(null)}
          onPick={({ item }) => { const inline = picking === "picture"; setPicking(null); void run(() => mail.attachItem(draftId, item.id, inline, csrf)); }} />
      )}
      {sketching && <SketchPad onClose={() => setSketching(false)} onInsert={(file) => { setSketching(false); void run(() => mail.upload(draftId, file, true, csrf)); }} />}
      {card && (
        <Modal label="Release this mail" onClose={() => setCard(null)}>
          <div className="flex flex-col gap-3 text-sm">
            <h2 className="font-semibold">Send this mail?</h2>
            {card.agent_touched && <p className="flex items-center gap-2 text-xs text-muted-foreground"><Sparkles className="h-3.5 w-3.5 text-accent" /> The agent wrote or changed it. Read the recipients.</p>}
            {!!card.reply_elsewhere.length && (
              <p className="rounded-md border border-amber-500/50 bg-amber-500/10 px-2 py-1 text-xs">The mail you answer asks for replies to {card.reply_elsewhere.join(", ")}, not to its sender.</p>
            )}
            {card.invisible > 0 && (
              <p role="alert" className="rounded-md border border-amber-500/50 bg-amber-500/10 px-2 py-1 text-xs">This mail contains {card.invisible} invisible character{card.invisible === 1 ? "" : "s"}. Text can be hidden in them; write the passage again if you do not know where they come from.</p>
            )}
            <dl className="grid grid-cols-[4.5rem_1fr] gap-x-3 gap-y-1 text-xs">
              <dt className="text-muted-foreground">From</dt><dd>{card.from}</dd>
              <dt className="text-muted-foreground">To</dt>
              <dd className="flex flex-col gap-0.5">
                {card.recipients.map((r) => (
                  <span key={`${r.field}-${r.email}`} className="break-all">
                    {r.field !== "to" && <span className="text-muted-foreground">{r.field}: </span>}{r.email}
                    {r.new && <span className="ml-2 rounded bg-amber-500/20 px-1.5 text-[11px] text-amber-600">not part of this conversation</span>}
                  </span>
                ))}
                {!card.recipients.length && <span className="text-red-500">no recipient</span>}
              </dd>
              <dt className="text-muted-foreground">Subject</dt><dd>{card.subject || "(none)"}</dd>
              <dt className="text-muted-foreground">Files</dt>
              <dd className="flex flex-col gap-0.5">
                {card.attachments.map((a) => (
                  <span key={a.id} className="break-all">
                    <a className="underline" href={mail.draftFileUrl(draftId, a.id)} download={a.name}>{a.name}</a> <span className="text-muted-foreground">{size(a.size)}</span>
                    {a.added_by === "agent" && <span className="ml-2 rounded bg-amber-500/20 px-1.5 text-[11px] text-amber-600">added by the agent{a.origin ? ` from ${a.origin}` : ""} - open it first</span>}
                  </span>
                ))}
                {!card.attachments.length && "none"}
              </dd>
              {card.invite?.events.map((ev, i) => (
                <React.Fragment key={i}>
                  <dt className="text-muted-foreground">{card.invite!.method === "REPLY" ? "Reply to" : "Invites to"}</dt>
                  <dd className="whitespace-pre-wrap break-words">
                    {[ev.title, days(ev), repeats(ev), ev.location, ev.notes, ev.attendees.join(", ")].filter(Boolean).join("\n")}
                  </dd>
                </React.Fragment>
              ))}
            </dl>
            <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded-md border border-border bg-card p-2 text-xs">{card.body}</pre>
            <div className="flex justify-end gap-2">
              <Button size="sm" variant="ghost" className="h-8 px-3" onClick={() => setCard(null)}>Back</Button>
              <Button size="sm" variant="accent" className="h-8 gap-1 px-3" disabled={busy || !card.recipients.length} onClick={() => void release()}>
                {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />} Send now
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}
