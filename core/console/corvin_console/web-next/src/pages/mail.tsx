/**
 * Mail & Calendar — the sidebar page of the Marketplace plugin `mail`.
 *
 * One panel for both, with the agent's chat beside it. The agent reads, writes drafts and proposes events through
 * `assistant.mail`; only the person sends (release card) and accepts proposals.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, CalendarDays, FolderDown, Forward, Inbox, Loader2, Mail, Paperclip, Plus, RefreshCw, Reply, ReplyAll, Search, Sparkles, Trash2, X } from "lucide-react";
import { PanelChat, readPref, storePref } from "@/components/chat/PanelChat";
import { Calendar } from "@/components/mail/Calendar";
import { Compose } from "@/components/mail/Compose";
import { Modal } from "@/components/mail/Modal";
import { Button } from "@/components/ui/button";
import * as api from "@/lib/api/mail";
import { useAuth } from "@/lib/auth";
import { setOpenMailContext } from "@/lib/canvas-context";
import { askConfirm } from "@/lib/dialogs";
import { isEmbedded } from "@/components/layout";
import { cn } from "@/lib/utils";

const SID_KEY = "corvin.mail.chatSid";
const OPEN_KEY = "corvin.mail.historyOpen";
const ACCOUNT_KEY = "corvin.mail.account";
const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";

const who = (people: api.Person[]) => people.map((p) => p.name || p.email).join(", ") || "(unknown)";
const when = (iso: string | null) => {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toDateString() === new Date().toDateString()
    ? d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString("en-GB", { day: "2-digit", month: "short" });
};

/** A timed event in the reader's own time zone; an all-day one by its dates. */
const span = (e: api.CalendarEvent) => e.all_day ? e.start.slice(0, 10) :
  `${new Date(e.start).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" })} – ${new Date(e.end).toLocaleString("en-GB", { dateStyle: new Date(e.start).toDateString() === new Date(e.end).toDateString() ? undefined : "medium", timeStyle: "short" })}`;

function AccountDialog({ presets, csrf, onDone, onClose }: {
  presets: Record<string, api.Preset>; csrf: string; onDone: (a: api.Account) => void; onClose: () => void;
}) {
  const [form, setForm] = React.useState<Record<string, string>>({ provider: "gmail", email: "", password: "", name: "", imap_host: "", smtp_host: "", imap_port: "993", smtp_port: "465", imap_security: "ssl", smtp_security: "ssl" });
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm({ ...form, [k]: e.target.value });
  const custom = form.provider === "custom";
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    const body: Record<string, unknown> = { provider: form.provider, email: form.email.trim(), password: form.password, name: form.name };
    if (custom) Object.assign(body, { imap_host: form.imap_host, imap_port: Number(form.imap_port), imap_security: form.imap_security, smtp_host: form.smtp_host, smtp_port: Number(form.smtp_port), smtp_security: form.smtp_security });
    try { onDone(await api.addAccount(body, csrf)); } catch (x) { setError(api.errorText(x)); } finally { setBusy(false); }
  };
  const input = (label: string, key: string, type = "text", required = true) => (
    <label className="flex flex-col gap-0.5 text-xs">{label}
      <input aria-label={label} type={type} required={required} autoComplete="off" className={field} value={form[key]} onChange={set(key)} />
    </label>
  );
  return (
    <Modal label="Add a mail account" onClose={onClose} className="max-w-md">
      <form onSubmit={submit} className="flex flex-col gap-2">
        <h2 className="text-sm font-semibold">Add a mail account</h2>
        <label className="flex flex-col gap-0.5 text-xs">Provider
          <select aria-label="Provider" className={field} value={form.provider} onChange={set("provider")}>
            {Object.entries(presets).map(([id, p]) => <option key={id} value={id}>{p.label}</option>)}
          </select>
        </label>
        <p className="text-xs text-muted-foreground">{presets[form.provider]?.help}</p>
        {input("E-mail address", "email", "email")}
        {input("App password", "password", "password")}
        {input("Your name", "name", "text", false)}
        {custom && (["imap", "smtp"] as const).map((side) => (
          <div key={side} className="grid grid-cols-[1fr_5rem_7rem] gap-2">
            {input(`${side.toUpperCase()} server`, `${side}_host`)}
            {input(`${side.toUpperCase()} port`, `${side}_port`, "number")}
            <label className="flex flex-col gap-0.5 text-xs">Security
              <select aria-label={`${side.toUpperCase()} security`} className={field} value={form[`${side}_security`]} onChange={set(`${side}_security`)}>
                <option value="ssl">TLS</option><option value="starttls">STARTTLS</option><option value="none">None (this computer only)</option>
              </select>
            </label>
          </div>
        ))}
        <p className="text-xs text-muted-foreground">The password is kept in the secret vault of this installation. The agent never sees it. Accounts that only allow a browser sign-in (Microsoft 365, Outlook.com) are not supported yet.</p>
        {error && <p role="alert" className="rounded-md border border-red-500/50 bg-red-500/10 px-2 py-1 text-xs">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={onClose}>Cancel</Button>
          <Button type="submit" size="sm" variant="accent" className="h-7 gap-1 px-3 text-xs" disabled={busy}>{busy && <Loader2 className="h-3 w-3 animate-spin" />} Sign in and add</Button>
        </div>
      </form>
    </Modal>
  );
}

export function MailPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [tab, setTab] = React.useState<"mail" | "calendar">("mail");
  const [accountId, setAccountId] = React.useState<string | null>(() => readPref(ACCOUNT_KEY));
  const [folder, setFolder] = React.useState("INBOX");
  const [search, setSearch] = React.useState("");
  const [query, setQuery] = React.useState("");
  const [limit, setLimit] = React.useState(50);
  const [uid, setUid] = React.useState<number | null>(null);
  const [validity, setValidity] = React.useState(0); // the folder numbering the open mail was listed with
  const [draftId, setDraftId] = React.useState<string | null>(null);
  const [draftVersion, setDraftVersion] = React.useState(0);
  const [day, setDay] = React.useState("");
  const [adding, setAdding] = React.useState(false);
  const [pending, setPending] = React.useState(false);
  const [note, setNote] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [chatOpen, setChatOpen] = React.useState(() => readPref(OPEN_KEY) !== "0");
  const [composerSlot, setComposerSlot] = React.useState<HTMLDivElement | null>(null);

  const setup = useQuery({ queryKey: ["mail", "accounts"], queryFn: api.accounts, retry: false });
  const accounts = setup.data?.accounts ?? [];
  const account = accounts.find((a) => a.account_id === accountId) ?? accounts[0];
  const id = account?.account_id ?? "";
  const folders = useQuery({ queryKey: ["mail", "folders", id], queryFn: () => api.folders(id), enabled: !!id, retry: false });
  const list = useQuery({
    queryKey: ["mail", "messages", id, folder, query, limit], queryFn: () => api.messages(id, folder, query, limit),
    enabled: !!id && tab === "mail", refetchInterval: 60_000, retry: false,
  });
  const open = useQuery({
    queryKey: ["mail", "message", id, folder, uid, validity], queryFn: () => api.message(id, folder, uid!, validity),
    enabled: !!id && uid !== null, retry: false, staleTime: 60_000,
  });
  const drafts = useQuery({ queryKey: ["mail", "drafts"], queryFn: api.drafts, refetchInterval: 4000, enabled: setup.isSuccess, retry: false });

  React.useEffect(() => {
    setOpenMailContext(account ? {
      accountId: account.account_id, folder, uid: tab === "mail" ? uid : null,
      draftId: tab === "mail" ? draftId : null, draftVersion, view: tab, day: tab === "calendar" ? day : "",
    } : null);
    return () => setOpenMailContext(null);
  }, [account, folder, uid, draftId, draftVersion, tab, day]);

  const fail = (e: unknown) => setError(api.errorText(e));
  const choose = (next: string) => { storePref(ACCOUNT_KEY, next); setAccountId(next); setFolder("INBOX"); setUid(null); setDraftId(null); };
  const write = () => api.createDraft({ account_id: id }, csrf).then((d) => { setTab("mail"); setDraftId(d.draft_id); }, fail);
  // One action at a time, and a late answer never pulls the reader away from what was opened meanwhile.
  const where = `${id}/${folder}/${uid}`;
  const here = React.useRef(where);
  here.current = where;
  const openDraft = (make: () => Promise<api.Draft>) => {
    const asked = here.current;
    setPending(true);
    return make().then((d) => { if (here.current === asked) { setDraftId(d.draft_id); setError(null); } }, fail)
      .finally(() => setPending(false));
  };
  const answer = (mode: "reply" | "reply_all" | "forward") => openDraft(() => api.reply(id, folder, uid!, mode, validity, csrf));
  const moveTo = (to: string) => api.move(id, folder, uid!, to, validity, csrf).then(() => {
    setUid(null);
    void qc.invalidateQueries({ queryKey: ["mail", "messages"] });
  }, fail);
  const dropDamaged = (d: api.Draft) => void askConfirm("This draft cannot be read. Delete it?", { ok: "Delete" })
    .then((yes) => { if (yes) api.deleteDraft(d.draft_id, csrf).then(() => void drafts.refetch(), fail); });
  const message = open.data;
  const listError = setup.error ?? folders.error ?? list.error ?? open.error;

  return (
    <div data-testid="mail-page" className={cn("flex flex-col overflow-hidden lg:flex-row",
      isEmbedded() ? "fixed inset-0 z-50 bg-background" : "-mx-6 -my-8 h-[calc(100vh-3.5rem)]")}>
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2">
        <h1 className="mr-1 text-sm font-semibold">Mail &amp; Calendar</h1>
        <div role="tablist" aria-label="Mail or calendar" className="flex rounded-md border border-border">
          {([["mail", "Mail", Mail], ["calendar", "Calendar", CalendarDays]] as const).map(([key, label, Icon]) => (
            <button key={key} role="tab" aria-selected={tab === key} onClick={() => setTab(key)}
              className={cn("flex items-center gap-1 px-3 py-1 text-xs", tab === key && "bg-accent/20 text-accent")}><Icon className="h-3.5 w-3.5" /> {label}</button>
          ))}
        </div>
        {accounts.length > 0 && (
          <select aria-label="Account" className={field} value={id} onChange={(e) => choose(e.target.value)}>
            {accounts.map((a) => <option key={a.account_id} value={a.account_id}>{a.email}</option>)}
          </select>
        )}
        <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" onClick={() => setAdding(true)} disabled={!setup.data}><Plus className="h-3.5 w-3.5" /> Add account</Button>
        {account && (
          <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" onClick={() => {
            void askConfirm(`Remove ${account.email} from CorvinOS?`, { detail: "The mails stay on the server. Its drafts and the stored password are deleted.", ok: "Remove" })
              .then((yes) => { if (yes) api.removeAccount(account.account_id, csrf).then(() => { choose(accounts.find((a) => a.account_id !== account.account_id)?.account_id ?? ""); void qc.invalidateQueries({ queryKey: ["mail"] }); }, fail); });
          }}><X className="h-3.5 w-3.5" /> Remove</Button>
        )}
        <span className="flex-1" />
        {note && <span role="status" className="text-xs text-muted-foreground">{note}</span>}
      </header>
      {(error || listError) && (
        <p role="alert" className="flex items-center gap-2 border-b border-red-500/50 bg-red-500/10 px-3 py-1.5 text-xs">
          <span className="flex-1">{error ?? api.errorText(listError)}</span>
          {error && <button aria-label="Dismiss" onClick={() => setError(null)}><X className="h-3 w-3" /></button>}
        </p>
      )}

          <div className="flex min-h-0 flex-1">
            {tab === "calendar" ? (
              <Calendar csrf={csrf} accountId={id || null} onSelectDay={setDay} onDraft={(d) => { setTab("mail"); setDraftId(d); }} />
            ) : !account ? (
              <div className="m-auto max-w-md p-6 text-center text-sm">
                <Mail className="mx-auto mb-3 h-8 w-8 text-accent" />
                <p className="mb-2 font-medium">Connect a mailbox</p>
                <p className="mb-4 text-muted-foreground">Gmail, iCloud, GMX, WEB.DE, Yahoo, Fastmail or any IMAP server. Several accounts work side by side. The agent can read and prepare mails; only you send them.</p>
                <Button size="sm" variant="accent" disabled={!setup.data} onClick={() => setAdding(true)}>Add account</Button>
              </div>
            ) : (
              <>
                <nav aria-label="Folders" className="flex w-36 shrink-0 xl:w-40 flex-col gap-0.5 overflow-auto border-r border-border p-2">
                  <Button size="sm" variant="accent" className="mb-2 h-8 gap-1" onClick={() => void write()}><Plus className="h-3.5 w-3.5" /> New mail</Button>
                  {(folders.data?.folders ?? []).map((f) => (
                    <button key={f.id} aria-current={folder === f.id ? "true" : undefined} onClick={() => { setFolder(f.id); setUid(null); setDraftId(null); setQuery(""); setSearch(""); setLimit(50); }}
                      className={cn("flex items-center gap-2 truncate rounded px-2 py-1 text-left text-xs", folder === f.id && !draftId ? "bg-accent/20 text-accent" : "hover:bg-muted")}>
                      {f.role === "inbox" ? <Inbox className="h-3.5 w-3.5 shrink-0" /> : f.role === "trash" ? <Trash2 className="h-3.5 w-3.5 shrink-0" /> : <Archive className="h-3.5 w-3.5 shrink-0 opacity-60" />}
                      <span className="truncate">{f.role === "inbox" ? "Inbox" : f.name}</span>
                    </button>
                  ))}
                  {!!drafts.data?.drafts.length && <h2 className="mt-3 px-2 text-[11px] font-semibold uppercase text-muted-foreground">Drafts</h2>}
                  {(drafts.data?.drafts ?? []).map((d) => (
                    <button key={d.draft_id} onClick={() => (d.damaged ? dropDamaged(d) : setDraftId(d.draft_id))} className={cn("flex items-center gap-1 rounded px-2 py-1 text-left text-xs", draftId === d.draft_id ? "bg-accent/20 text-accent" : "hover:bg-muted")}>
                      {d.agent_touched && <Sparkles className="h-3 w-3 shrink-0 text-accent" />}
                      <span className="truncate">{d.subject || "(no subject)"}</span>
                      {d.status === "ready" && <span className="ml-auto shrink-0 rounded bg-accent/20 px-1 text-[10px]">ready</span>}
                    </button>
                  ))}
                </nav>
                <div className={cn("min-w-0 flex-1 flex-col border-r border-border xl:flex xl:w-72 xl:flex-none", draftId || uid !== null ? "hidden" : "flex")}>
                  <form className="flex items-center gap-1 border-b border-border p-2" onSubmit={(e) => { e.preventDefault(); setQuery(search); setUid(null); }}>
                    <Search className="h-3.5 w-3.5 text-muted-foreground" />
                    <input aria-label="Search mail" placeholder="Search this folder" className={cn(field, "min-w-0 flex-1")} value={search} onChange={(e) => setSearch(e.target.value)} />
                    <button type="button" aria-label="Refresh" onClick={() => void list.refetch()}><RefreshCw className={cn("h-3.5 w-3.5", list.isFetching && "animate-spin")} /></button>
                  </form>
                  <ul className="min-h-0 flex-1 overflow-auto" aria-label="Messages">
                    {list.isLoading && <li className="p-3 text-xs text-muted-foreground">Loading…</li>}
                    {list.data && !list.data.items.length && <li className="p-3 text-xs text-muted-foreground">{query ? "Nothing found." : "This folder is empty."}</li>}
                    {(list.data?.items ?? []).map((m) => (
                      <li key={m.uid}>
                        <button onClick={() => { setUid(m.uid); setValidity(list.data?.validity ?? 0); setDraftId(null); }} className={cn("block w-full border-b border-border px-3 py-2 text-left", uid === m.uid && !draftId ? "bg-accent/15" : "hover:bg-muted")}>
                          <span className="flex items-baseline gap-2"><span className={cn("min-w-0 flex-1 truncate text-xs", !m.seen && "font-semibold")}>{who(m.from)}</span><span className="shrink-0 text-[11px] text-muted-foreground">{when(m.date)}</span></span>
                          <span className={cn("flex items-center gap-1 text-xs", m.seen ? "text-muted-foreground" : "font-medium")}>
                            {!m.seen && <span aria-label="Unread" className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />}
                            <span className="truncate">{m.subject || "(no subject)"}</span>{m.has_attachment && <Paperclip className="h-3 w-3 shrink-0" />}
                          </span>
                        </button>
                      </li>
                    ))}
                    {list.data && list.data.total > list.data.items.length && limit < 200 && (
                      <li className="p-2 text-center"><button className="text-xs text-accent" onClick={() => setLimit(limit + 50)}>Show older</button></li>
                    )}
                  </ul>
                </div>
                <div className={cn("min-w-0 flex-1 flex-col xl:flex", draftId || uid !== null ? "flex" : "hidden")}>
                  {draftId ? (
                    <Compose key={draftId} draftId={draftId} accounts={accounts} csrf={csrf} onVersion={setDraftVersion}
                      onClose={(text) => { setDraftId(null); if (text) setNote(text); }} />
                  ) : uid === null ? (
                    <p className="m-auto p-4 text-center text-xs text-muted-foreground">Select a mail, or ask the agent below:<br />“Summarise what came in today” · “Draft an answer to the last mail from Ada”</p>
                  ) : !message ? (
                    <p className="p-4 text-xs text-muted-foreground"><Loader2 className="inline h-3.5 w-3.5 animate-spin" /> Opening…</p>
                  ) : (
                    <article className="min-h-0 flex-1 overflow-auto p-4" data-testid="reading">
                      <div className="mb-2 flex flex-wrap items-center gap-1">
                        <Button size="sm" variant="ghost" className="h-7 px-2 text-xs xl:hidden" onClick={() => setUid(null)}>Back</Button>
                        <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" disabled={pending} onClick={() => void answer("reply")}><Reply className="h-3.5 w-3.5" /> Reply</Button>
                        <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" disabled={pending} onClick={() => void answer("reply_all")}><ReplyAll className="h-3.5 w-3.5" /> Reply all</Button>
                        <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" disabled={pending} onClick={() => void answer("forward")}><Forward className="h-3.5 w-3.5" /> Forward</Button>
                        <span className="flex-1" />
                        <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" onClick={() => void moveTo("archive")}><Archive className="h-3.5 w-3.5" /> Archive</Button>
                        <Button size="sm" variant="ghost" className="h-7 gap-1 px-2 text-xs" onClick={() => void moveTo("trash")}><Trash2 className="h-3.5 w-3.5" /> Trash</Button>
                      </div>
                      <h2 className="text-base font-semibold">{message.subject || "(no subject)"}</h2>
                      <p className="mb-1 text-xs"><strong>{who(message.from)}</strong> <span className="text-muted-foreground">&lt;{message.from[0]?.email}&gt;</span></p>
                      <p className="mb-3 text-xs text-muted-foreground">To {who(message.to)}{message.cc.length ? ` · Cc ${who(message.cc)}` : ""} · {message.date ? new Date(message.date).toLocaleString("en-GB") : ""}</p>
                      {message.invite?.events[0] && (
                        <div className="mb-3 rounded-md border border-accent/50 bg-accent/10 p-3 text-xs">
                          <p className="font-medium">Invitation: {message.invite.events[0].title}</p>
                          <p className="mb-2 text-muted-foreground">{span(message.invite.events[0])} {message.invite.events[0].location}</p>
                          <div className="flex gap-2">
                            {(["accept", "tentative", "decline"] as const).map((a) => (
                              <Button key={a} size="sm" variant={a === "accept" ? "accent" : "ghost"} className="h-7 px-3 text-xs capitalize"
                                disabled={pending} onClick={() => void openDraft(() => api.answerInvite(id, folder, uid, a, validity, csrf).then((r) => r.draft))}>{a}</Button>
                            ))}
                          </div>
                        </div>
                      )}
                      <pre className="whitespace-pre-wrap break-words font-sans text-sm leading-relaxed">{message.text}</pre>
                      {!!message.attachments.length && (
                        <ul className="mt-4 flex flex-wrap gap-2 border-t border-border pt-3">
                          {message.attachments.map((a) => (
                            <li key={a.index} className="flex items-center gap-2 rounded-md border border-border bg-card px-2 py-1 text-xs">
                              <Paperclip className="h-3 w-3" />
                              <a className="underline" href={api.attachmentUrl(id, folder, uid, a.index, validity)} download={a.name}>{a.name}</a>
                              <button aria-label={`Save ${a.name} to Storage`} title="Save to Storage"
                                onClick={() => void api.saveAttachment(id, folder, uid, a.index, validity, csrf).then((item) => setNote(`${item.name} is in Storage.`), fail)}><FolderDown className="h-3.5 w-3.5" /></button>
                            </li>
                          ))}
                        </ul>
                      )}
                    </article>
                  )}
                </div>
              </>
            )}
          </div>
          <div ref={setComposerSlot} data-testid="mail-composer" className="shrink-0 border-t border-border" />
      </div>
      <section aria-label="Chat" className={cn(
        "flex min-h-0 shrink-0 flex-col overflow-hidden border-t border-border bg-background lg:border-l lg:border-t-0",
        chatOpen ? "h-[35%] lg:h-full lg:w-[clamp(18rem,22vw,26rem)]" : "lg:h-full lg:w-11",
      )}>
        {session && composerSlot && (
          <PanelChat csrf={session.csrf_token} open={chatOpen} composerSlot={composerSlot} chatTitle="Mail" sidKey={SID_KEY}
            onToggle={() => { storePref(OPEN_KEY, chatOpen ? "0" : "1"); setChatOpen(!chatOpen); }} />
        )}
      </section>
      {adding && setup.data && (
        <AccountDialog presets={setup.data.presets} csrf={csrf} onClose={() => setAdding(false)}
          onDone={(a) => { setAdding(false); void qc.invalidateQueries({ queryKey: ["mail"] }); choose(a.account_id); }} />
      )}
    </div>
  );
}
