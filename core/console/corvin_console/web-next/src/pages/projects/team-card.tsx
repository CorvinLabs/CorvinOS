/**
 * The team side of one project (ADR-2343): everything is in ONE repository, one button syncs it, one file lets a teammate join.
 *
 * The card always offers the single next step: save -> name the team's repository -> first sync (which says what becomes readable
 * for whom, once) -> hand out the project file. Every sentence about git comes from the server; nothing is uploaded without a click.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Download, RefreshCw, Save, Users } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api/client";
import { getRepository, projectFileUrl, saveProject, setRepositoryAddress, syncProject, type RepositoryState } from "@/lib/api/projects";
import { cn } from "@/lib/utils";
import { reasonOf, savedSentence, stateSentence, syncedSentence } from "./team-logic";
import { explain } from "./wizard";

export const REPO_KEY = (id: string) => ["projects", "repository", id] as const;

export function TeamCard({ projectId, csrf, onChanged }: { projectId: string; csrf: string; onChanged: () => void }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: REPO_KEY(projectId), queryFn: ({ signal }) => getRepository(projectId, signal), refetchInterval: 20_000, retry: false });
  const [editing, setEditing] = useState(false);
  const [url, setUrl] = useState("");
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [ask, setAsk] = useState<string | null>(null);            // the server's sentence about who will be able to read the project
  const done = (r: RepositoryState, sentence: string | null) => {
    setError(null); setAsk(null); setNote(sentence);
    qc.setQueryData(REPO_KEY(projectId), r);
    for (const k of ["health", "glance", "structure", "changes"]) void qc.invalidateQueries({ queryKey: ["projects", k] });
    void qc.invalidateQueries({ queryKey: ["task-tracking"] });
    onChanged();
  };
  const fail = (e: unknown) => {
    setNote(null);
    if (e instanceof ApiError && reasonOf(e) === "confirm_required") { setError(null); setAsk(explain(e)); return; }
    setAsk(null); setError(explain(e));
    void q.refetch();
  };
  const save = useMutation({ mutationFn: () => saveProject(projectId, csrf), onSuccess: (r) => done(r, savedSentence(r)), onError: fail });
  const sync = useMutation({ mutationFn: (confirm: boolean) => syncProject(projectId, confirm, csrf), onSuccess: (r) => done(r, syncedSentence(r)), onError: fail });
  const remote = useMutation({
    mutationFn: () => setRepositoryAddress(projectId, url.trim(), csrf),
    onSuccess: (r) => { setEditing(false); done(r, null); sync.mutate(false); },      // straight on: the first sync asks before anything leaves
    onError: fail,
  });
  const r = q.data;
  const busy = save.isPending || sync.isPending || remote.isPending;
  if (q.error || !r) {
    return q.error ? <p className="text-sm text-muted-foreground" data-testid="team-error">The project's repository could not be read: {explain(q.error)}</p> : null;
  }
  const clean = r.one_repository && r.unsaved === 0 && r.has_repository;
  return (
    <section className="space-y-3 rounded-lg border p-4" aria-label="Repository and team" data-testid="team-card" data-one={String(r.one_repository)}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h2 className="flex items-center gap-2 font-medium"><Users className="h-4 w-4" aria-hidden /> Repository and team</h2>
          <p className={cn("text-sm", clean ? "text-muted-foreground" : "text-amber-800 dark:text-amber-300")} data-testid="team-state">
            {clean && <Check className="mr-1 inline h-4 w-4 text-emerald-600" aria-hidden />}{stateSentence(r)}
          </p>
          {r.remote && <p className="break-all font-mono text-xs text-muted-foreground" data-testid="team-remote">{r.remote}</p>}
        </div>
        <div className="flex flex-wrap gap-2">
          {!r.remote && (
            <Button size="sm" variant={clean ? "outline" : "default"} disabled={busy || clean || !!r.note} onClick={() => save.mutate()} data-testid="team-save">
              <Save className="mr-2 h-4 w-4" aria-hidden /> {save.isPending ? "Saving…" : "Save"}
            </Button>
          )}
          {r.remote ? (
            <Button size="sm" disabled={busy || !!r.note} onClick={() => sync.mutate(false)} data-testid="team-sync">
              <RefreshCw className={cn("mr-2 h-4 w-4", sync.isPending && "animate-spin")} aria-hidden /> {sync.isPending ? "Syncing…" : "Sync with team"}
            </Button>
          ) : !editing && (
            <Button size="sm" variant="outline" disabled={busy || !!r.note} onClick={() => setEditing(true)} data-testid="team-share">Share with a team…</Button>
          )}
          {r.confirmed && (
            <Button asChild size="sm" variant="outline">
              <a href={projectFileUrl(projectId)} download={r.file_name} data-testid="team-file"><Download className="mr-2 h-4 w-4" aria-hidden /> Project file</a>
            </Button>
          )}
        </div>
      </div>
      {r.note && <p className="text-sm text-amber-800 dark:text-amber-300" data-testid="team-note">{r.note}</p>}
      {editing && !r.remote && (
        <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); remote.mutate(); }} data-testid="team-address-form">
          <label className="block text-sm">Address of an empty repository your team can reach
            <input autoFocus className="mt-1 w-full rounded border bg-background px-2 py-1 font-mono text-sm" value={url} maxLength={500}
              onChange={(e) => { setUrl(e.target.value); setError(null); }} placeholder="https://github.com/team/project.git" data-testid="team-address" />
          </label>
          <div className="flex gap-2">
            <Button size="sm" type="submit" disabled={busy || !url.trim()} data-testid="team-address-save">Continue</Button>
            <Button size="sm" type="button" variant="ghost" disabled={busy} onClick={() => { setEditing(false); setError(null); }}>Cancel</Button>
          </div>
        </form>
      )}
      {ask && (
        <div role="alert" className="space-y-2 rounded-lg border border-amber-500/50 p-3 text-sm" data-testid="team-confirm">
          <p>{ask}</p>
          <div className="flex gap-2">
            <Button size="sm" disabled={busy} onClick={() => sync.mutate(true)} data-testid="team-confirm-yes">Upload</Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setAsk(null)} data-testid="team-confirm-no">Not now</Button>
          </div>
        </div>
      )}
      {r.confirmed && !ask && !error && (
        <p className="text-sm text-muted-foreground" data-testid="team-hint">
          For a teammate: send the project file and give them access to the repository. In their Corvin they choose Projects, Join a project, and the file.
        </p>
      )}
      {note && <p role="status" className="text-sm" data-testid="team-result">{note}</p>}
      {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300" data-testid="team-failed">{error}</p>}
    </section>
  );
}
