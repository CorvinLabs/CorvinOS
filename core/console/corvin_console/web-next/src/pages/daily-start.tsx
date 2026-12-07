/**
 * Daily Start — the console panel of the marketplace plugin
 * plugins/buildin/knowledge_management/daily_start (routes/daily_start_api.py).
 *
 * Goals for today, a shopping list, reminders and notes. One field takes a typed or
 * dictated sentence ("Remind me tomorrow at nine about the dentist"); dictation uses the
 * console's own speech path (useVoiceInput: Web Speech API, else /voice/transcribe), and
 * "Read my day aloud" the console's own text-to-speech (/voice/tts). Without a microphone
 * — or when speech fails — everything works by typing, and the overview is shown as text.
 *
 * Mounted only while the plugin is installed AND enabled (capability manifest →
 * manifestPanelRoutes, component "DailyStartPage").
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertCircle, Check, Loader2, MessagesSquare, Mic, RefreshCw, Send, Sparkles, Square, Trash2, Volume2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { ApiError } from "@/lib/api/client";
import { useAuth } from "@/lib/auth";
import { useVoiceInput } from "@/hooks/use-voice-input";
import { ttsBlob } from "@/lib/api/memory";
import {
  KIND_LABEL, KIND_ORDER, browserTimeZone, deleteEntry, entryDue, getOverview, getState, groupEntries,
  mirrorNote, needsZoneFix, removeExamples, replyLang, retryOutcome, seedExamples, sendCommand, serverTimeZone, setDone, showRetry,
  syncMirrors, type Entry,
  type DailyStartState,
} from "@/lib/api/daily-start";

const QK = ["daily-start", "state"] as const;

function errText(e: unknown): string {
  if (e instanceof ApiError) return e.message || `HTTP ${e.status}`;
  return e instanceof Error ? e.message : String(e);
}

export function DailyStartPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const tz = useMemo(() => browserTimeZone(), []);           // display: undefined = the browser's own clock
  const serverTz = useMemo(() => serverTimeZone(), []);     // sent: the IANA name, else the UTC offset (R5-3)
  const lang = useMemo(() => replyLang(typeof navigator !== "undefined" ? navigator.language : undefined), []);
  const [text, setText] = useState("");
  const [reply, setReply] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [overview, setOverview] = useState<string | null>(null);
  const [retryNote, setRetryNote] = useState<string | null>(null);
  const [speaking, setSpeaking] = useState(false);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const hasMic = typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia;

  const state = useQuery({ queryKey: QK, queryFn: getState, refetchInterval: 20_000 });
  const put = (st: DailyStartState) => qc.setQueryData(QK, st);

  const command = useMutation({
    mutationFn: (vars: { t: string; via: "panel" | "voice" }) => sendCommand(csrf, vars.t, vars.via, lang, serverTz),
    onSuccess: (r) => { put(r.state); setReply(r.reply); setError(null); setText(""); },
    onError: (e) => { setReply(null); setError(errText(e)); },
  });
  const seed = useMutation({ mutationFn: () => seedExamples(csrf, serverTz), onSuccess: (r) => put(r.state), onError: (e) => setError(errText(e)) });
  const unseed = useMutation({ mutationFn: () => removeExamples(csrf), onSuccess: (r) => put(r.state), onError: (e) => setError(errText(e)) });
  const done = useMutation({ mutationFn: (v: { id: string; done: boolean }) => setDone(csrf, v.id, v.done), onSuccess: (r) => put(r.state), onError: (e) => setError(errText(e)) });
  const del = useMutation({ mutationFn: (id: string) => deleteEntry(csrf, id), onSuccess: (r) => put(r.state), onError: (e) => setError(errText(e)) });
  const retry = useMutation({
    mutationFn: () => syncMirrors(csrf, serverTz),
    onMutate: () => setRetryNote(null),
    onSuccess: (r) => { put(r.state); setRetryNote(retryOutcome(r)); },
    onError: (e) => setError(errText(e)),
  });

  // examples a chat build seeded on the server have no zone yet: fix them once in the browser's zone (R3-B5)
  const zoneFixSent = useRef(false);
  useEffect(() => {
    if (!state.data || !csrf || zoneFixSent.current || !needsZoneFix(state.data, serverTz)) return;
    zoneFixSent.current = true;
    syncMirrors(csrf, serverTz).then((r) => put(r.state)).catch((e) => setError(errText(e)));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.data, csrf, serverTz]);

  const dictatedVia = useRef<"panel" | "voice">("panel");
  const { recording, startRecording, stopRecording } = useVoiceInput({
    value: text,
    onChange: (v) => { dictatedVia.current = "voice"; setText(v); },
    csrf,
    disabled: command.isPending,
    onError: (m) => setError(`Dictation is not available (${m}). You can type instead.`),
  });

  const submit = useCallback(() => {
    const t = text.trim();
    if (!t) { setError("Type a sentence first, e.g. “Remind me tomorrow at nine about the dentist”."); return; }
    command.mutate({ t, via: dictatedVia.current });
    dictatedVia.current = "panel";
  }, [text, command]);

  const readAloud = useCallback(async () => {
    setError(null);
    let ov: string;
    try {
      ov = (await getOverview(lang, serverTz)).text;
    } catch (e) {
      setError(errText(e));
      return;
    }
    setOverview(ov);
    try {
      setSpeaking(true);
      const blob = await ttsBlob(ov, lang, csrf, undefined, undefined, true);
      if (!blob || blob.size === 0) throw new Error("no audio came back");
      const url = URL.createObjectURL(blob);
      audioRef.current?.pause();
      const a = new Audio(url);
      audioRef.current = a;
      a.onended = () => { setSpeaking(false); URL.revokeObjectURL(url); };
      a.onerror = () => { setSpeaking(false); setError("Read-aloud failed to play; the overview is shown below."); };
      await a.play();
    } catch (e) {
      setSpeaking(false);
      setError(`Read-aloud is not available here (${errText(e)}); the overview is shown below.`);
    }
  }, [csrf, lang, serverTz]);

  if (state.isLoading) {
    return <div className="flex items-center gap-2 p-6 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" /> Loading Daily Start…</div>;
  }
  if (state.isError || !state.data) {
    return (
      <div className="p-6" data-testid="daily-start-panel">
        <Card><CardContent className="flex items-center gap-2 p-4 text-sm text-destructive">
          <AlertCircle className="h-4 w-4" /> Daily Start could not be loaded: {errText(state.error)}
        </CardContent></Card>
      </div>
    );
  }
  const st = state.data;
  const groups = groupEntries(st.entries);
  const busy = command.isPending;

  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-4 p-4 md:p-6" data-testid="daily-start-panel" data-marker="daily-start-panel-v1">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold"><Sparkles className="h-6 w-6 text-primary" /> Daily Start</h1>
          <p className="text-sm text-muted-foreground">Goals for today, your shopping list, reminders and notes — typed or dictated.</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" onClick={readAloud} disabled={speaking} data-testid="daily-start-read-aloud">
            {speaking ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Volume2 className="mr-2 h-4 w-4" />} Read my day aloud
          </Button>
          {!st.examples_seeded && (
            <Button variant="outline" onClick={() => seed.mutate()} disabled={seed.isPending} data-testid="daily-start-seed">
              {seed.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} Add examples
            </Button>
          )}
          {st.examples > 0 && (
            <Button variant="outline" onClick={() => unseed.mutate()} disabled={unseed.isPending} data-testid="daily-start-remove-examples">
              {unseed.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <X className="mr-2 h-4 w-4" />} Remove examples ({st.examples})
            </Button>
          )}
        </div>
      </div>

      <Card>
        <CardContent className="flex flex-col gap-2 p-4">
          <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); submit(); }}>
            <Input
              value={text}
              onChange={(e) => { dictatedVia.current = "panel"; setText(e.target.value); }}
              placeholder="Type or dictate — e.g. Remind me tomorrow at nine about the dentist"
              maxLength={500}
              aria-label="Daily Start command"
              data-testid="daily-start-input"
            />
            {hasMic && (
              <Button type="button" variant={recording ? "destructive" : "outline"} size="icon"
                onClick={() => (recording ? stopRecording() : void startRecording())}
                aria-label={recording ? "Stop dictation" : "Dictate"} data-testid="daily-start-mic">
                {recording ? <Square className="h-4 w-4" /> : <Mic className="h-4 w-4" />}
              </Button>
            )}
            <Button type="submit" disabled={busy} data-testid="daily-start-send">
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}<span className="ml-2">Add</span>
            </Button>
          </form>
          {!hasMic && <p className="text-xs text-muted-foreground" data-testid="daily-start-no-mic">No microphone available — type your sentence instead.</p>}
          {reply && <p className="text-sm text-emerald-700 dark:text-emerald-400" data-testid="daily-start-reply">{reply}</p>}
          {error && <p className="text-sm text-destructive" role="alert" data-testid="daily-start-error">{error}</p>}
          {overview && (
            <div className="rounded-md bg-muted p-3 text-sm" data-testid="daily-start-overview">{overview}</div>
          )}
        </CardContent>
      </Card>

      <div className="grid gap-4 md:grid-cols-2">
        {KIND_ORDER.map((kind) => (
          <Card key={kind} data-testid={`daily-start-section-${kind}`}>
            <CardHeader className="pb-2">
              <CardTitle className="text-base">{KIND_LABEL[kind]}</CardTitle>
              <CardDescription>{groups[kind].length === 0 ? "Nothing here yet." : `${groups[kind].length} item${groups[kind].length === 1 ? "" : "s"}`}</CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-1">
              {groups[kind].map((e) => (
                <EntryRow key={e.id} e={e} tz={tz}
                  onDone={(d) => done.mutate({ id: e.id, done: d })}
                  onDelete={() => del.mutate(e.id)} />
              ))}
            </CardContent>
          </Card>
        ))}
      </div>

      <p className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground" data-testid="daily-start-mirrors">
        <span>{mirrorNote(st)}</span>
        {showRetry(st) && (
          <button type="button" onClick={() => retry.mutate()} disabled={retry.isPending}
            className="inline-flex items-center gap-1 underline disabled:opacity-50" data-testid="daily-start-retry">
            <RefreshCw className={`h-3 w-3 ${retry.isPending ? "animate-spin" : ""}`} /> Retry now
          </button>
        )}
        {st.talk_sid && (
          <Link to={`/app/chat/${st.talk_sid}`} className="inline-flex items-center gap-1 underline" data-testid="daily-start-open-chat">
            <MessagesSquare className="h-3 w-3" /> Open conversation
          </Link>
        )}
        {st.kb_target?.startsWith("project:") && (
          <Link to={`/app/initiatives?scope=${encodeURIComponent(st.kb_target)}`} className="underline">Open tasks</Link>
        )}
      </p>
      {retryNote && <p className="text-xs text-muted-foreground" role="status" data-testid="daily-start-retry-note">{retryNote}</p>}
    </div>
  );
}

function EntryRow({ e, tz, onDone, onDelete }: { e: Entry; tz?: string; onDone: (d: boolean) => void; onDelete: () => void }) {
  const due = entryDue(e, new Date(), tz);
  return (
    <div className="group flex items-center gap-2 rounded-md px-1 py-1 hover:bg-muted/50" data-testid="daily-start-entry" data-kind={e.kind} data-example={e.example ? "1" : "0"}>
      <button type="button" onClick={() => onDone(!e.done)} aria-label={e.done ? "Mark as open" : "Mark as done"}
        className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border ${e.done ? "bg-primary text-primary-foreground" : ""}`}>
        {e.done && <Check className="h-3 w-3" />}
      </button>
      <span className={`flex-1 break-words text-sm ${e.done ? "text-muted-foreground line-through" : ""}`} data-testid="daily-start-entry-title">{e.title}</span>
      {due && <span className="shrink-0 text-xs text-muted-foreground" data-testid="daily-start-entry-due">{due}</span>}
      {e.example && <Badge variant="secondary" className="shrink-0">Example</Badge>}
      <button type="button" onClick={onDelete} aria-label={`Delete ${e.title}`} className="shrink-0 text-muted-foreground hover:text-destructive" data-testid="daily-start-delete">
        <Trash2 className="h-4 w-4" />
      </button>
    </div>
  );
}

export default DailyStartPage;
