/**
 * The project button in a chat's header (CONCEPT-0127 D5): shows which project this chat works in, with its class and what the
 * assistant may do; opens a menu with a multiple-choice list of projects ("No project" first), links to the project's storage and
 * settings, and the change view. One click attaches; a refusal (the data class may not go to this engine) is said in words.
 */
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, AlertTriangle, ChevronDown, FileDiff, FolderKanban, FolderOpen, Settings } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { attachProject, detachProject, getActivity, getChanges, getChatAttachment, listProjects, type ProjectSummary } from "@/lib/api/projects";
import { AccessBadge, ClassBadge, StorageBadge } from "./badges";
import { anyWorking } from "./activity-logic";
import { whereLabel } from "./encodings";
import { ChangesPanel, changesKey } from "./changes-panel";
import { ExplorerPanel } from "./explorer-panel";
import { accessOf, badgeLine, classOf, protectionHref, roleLabel } from "./roles";
import { explain } from "./wizard";

const attachKey = (sid: string) => ["projects", "chat-attachment", sid] as const;

export function ProjectMenu({ sid, streaming, placement = "below" }: {
  sid: string;
  streaming: boolean;
  /** Where the menu opens: "above" when the button sits beside an input at the bottom of the page. */
  placement?: "below" | "above";
}) {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [panel, setPanel] = useState(false);
  const [explorer, setExplorer] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const att = useQuery({ queryKey: attachKey(sid), queryFn: ({ signal }) => getChatAttachment(sid, signal), staleTime: 15_000, retry: false });
  const list = useQuery({ queryKey: ["projects", "list"], queryFn: ({ signal }) => listProjects(signal), staleTime: 10_000, retry: false, enabled: open || !!att.data?.project_id });
  const pid = att.data?.project_id ?? null;
  const projects: ProjectSummary[] = (list.data?.projects ?? []).filter((p) => p.state === "ok");
  const current = projects.find((p) => p.id === pid);
  const changes = useQuery({ queryKey: changesKey(pid ?? "", null), enabled: !!pid, retry: false, refetchInterval: 15_000,
    queryFn: ({ signal }) => getChanges(pid as string, null, signal) });
  const count = changes.data?.files.length ?? 0;
  // the live dot reads the cheap snapshot (it starts no watcher and opens no stream): an agent working on this project, in ANY chat
  const activity = useQuery({ queryKey: ["projects", "activity-dot", pid ?? ""], enabled: !!pid, retry: false, refetchInterval: 8000,
    queryFn: ({ signal }) => getActivity(pid as string, null, signal) });
  const live = !!pid && anyWorking(activity.data?.agents ?? []);

  // a finished turn may have changed files: look again as soon as the answer is complete
  const wasStreaming = useRef(streaming);
  useEffect(() => {
    if (wasStreaming.current && !streaming && pid) void qc.invalidateQueries({ queryKey: ["projects", "changes", pid] });
    wasStreaming.current = streaming;
  }, [streaming, pid, qc]);

  const button = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open) {
      wasOpen.current = true;
      // focus goes INTO the dialog the button announces: the checked project (or the first option)
      requestAnimationFrame(() => (root.current?.querySelector<HTMLElement>("input[type=radio]:checked") ?? root.current?.querySelector<HTMLElement>("input[type=radio]"))?.focus());
    } else {
      setSel(undefined);                                    // an arrowed-to but never committed choice does not survive a close
      if (wasOpen.current) {
        wasOpen.current = false;
        // only when focus would otherwise be lost (on <body>, or still inside the menu that just closed): a click on the composer or a
        // side panel that took focus keeps it
        requestAnimationFrame(() => {
          const a = document.activeElement;
          if (!a || a === document.body) button.current?.focus();
        });
      }
    }
  }, [open]);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => { if (root.current && !root.current.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDown); document.removeEventListener("keydown", onKey); };
  }, [open]);

  const choose = useMutation({
    mutationFn: async (id: string | null) => (id ? attachProject(id, sid, csrf) : detachProject(sid, csrf)),
    onSuccess: () => { setError(null); setSel(undefined); setOpen(false); void qc.invalidateQueries({ queryKey: attachKey(sid) }); void qc.invalidateQueries({ queryKey: ["projects", "changes"] }); },
    onError: (e) => setError(explain(e)),
  });

  // Arrow keys move through a radio group and fire change (and a synthetic click with detail 0) on every step: that only SELECTS here.
  // A real click attaches at once; from the keyboard, Enter or the "Use" button commits the selection (adversarial review round 4).
  const [sel, setSel] = useState<string | null | undefined>(undefined);
  const commit = (id: string | null) => {
    if (choose.isPending) return;
    if (id === (pid ?? null)) { setSel(undefined); return; }
    choose.mutate(id);                                   // `sel` is cleared when it succeeds; on a refusal the button (and focus) stays
  };
  const pick = (id: string | null) => ({
    onChange: () => { if (!choose.isPending) setSel(id); },
    onClick: (e: { detail: number }) => { if (e.detail > 0) commit(id); },
    onKeyDown: (e: { key: string; preventDefault: () => void }) => { if (e.key === "Enter") { e.preventDefault(); commit(id); } },
  });
  const label = current?.title ?? att.data?.title ?? (pid ? pid : "Project");
  return (
    <div ref={root} className="relative" data-testid="project-menu">
      <button ref={button} type="button" onClick={() => { setOpen((o) => !o); setError(null); }} aria-haspopup="dialog" aria-expanded={open}
        data-testid="project-menu-button" data-attached={pid ? "yes" : "no"}
        title={pid && current ? `${label} - ${badgeLine(current)}` : "Choose a project for this chat"}
        className="inline-flex max-w-[14rem] items-center gap-1.5 rounded-full border border-border px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground">
        {att.data?.withheld ? <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" aria-label="Not sent to the assistant" data-testid="project-menu-withheld-icon" />
          : <FolderKanban className="h-3.5 w-3.5 shrink-0" aria-hidden />}
        <span className="truncate" data-testid="project-menu-label">{label}</span>
        {live && <span className="h-2 w-2 shrink-0 rounded-full bg-emerald-500 motion-safe:animate-pulse" data-testid="project-live-dot" role="img" aria-label="An agent is working on this project" />}
        {pid && count > 0 && <span className="rounded-full bg-primary/15 px-1.5 font-mono text-[10px] text-foreground" data-testid="project-menu-count" aria-label={`${count} changed files`}>{count}</span>}
        <ChevronDown className="h-3 w-3 shrink-0" aria-hidden />
      </button>

      {open && (
        <div role="dialog" aria-label="Project for this chat" data-testid="project-menu-panel"
          className={`fixed inset-x-2 z-40 space-y-2 overflow-auto rounded-lg border border-border bg-popover p-2 text-sm shadow-lg sm:absolute sm:inset-x-auto sm:w-[22rem] ${
            placement === "above" ? "bottom-20 max-h-[45vh] lg:max-h-[65vh] sm:bottom-full sm:left-0 sm:mb-1" : "top-14 max-h-[75vh] sm:right-0 sm:top-full sm:mt-1"}`}>
          <p className="px-1 text-xs text-muted-foreground">Project for this chat</p>
          {att.data?.withheld && (
            <p role="status" className="rounded border border-amber-600/40 p-2 text-xs" data-testid="project-menu-withheld">
              Attached, but not sent to the assistant right now: {att.data.withheld}
            </p>
          )}
          {pid && att.data?.write_withheld && (
            <p role="status" className="rounded border border-amber-600/40 p-2 text-xs" data-testid="project-menu-write-withheld">
              The assistant reads only in this chat: {att.data.write_withheld}.
            </p>
          )}
          {pid && att.data?.tools_withheld && (
            <p role="status" className="rounded border border-amber-600/40 p-2 text-xs" data-testid="project-menu-tools">
              This project's tools are not given to this chat. They reach a chat only when the assistant may edit files.{" "}
              <Link className="underline" to={protectionHref(pid)} onClick={() => setOpen(false)} data-testid="project-menu-tools-link">Change what the assistant may do</Link>
            </p>
          )}
          <div role="radiogroup" aria-label="Project" className="space-y-1">
            <label className="flex cursor-pointer items-center gap-2 rounded border p-2 hover:border-primary/40">
              <input type="radio" name="chat-project" checked={(sel === undefined ? pid ?? null : sel) === null} data-testid="project-option" data-project=""
                aria-disabled={choose.isPending} {...pick(null)} />
              <span>No project</span>
            </label>
            {list.isLoading && <p className="px-1 text-xs text-muted-foreground">Loading projects…</p>}
            {(list.error || att.error) && (
              <p role="alert" className="rounded border border-red-600/40 p-2 text-xs text-red-800 dark:text-red-300" data-testid="project-menu-load-error">
                {att.error ? "The project attached to this chat could not be read, so the choice below may not show it." : "The projects could not be loaded."}
                {" "}<button type="button" className="underline" onClick={() => { void list.refetch(); void att.refetch(); }}>Try again</button>
              </p>
            )}
            {projects.map((p) => (
              <label key={p.id} className="flex cursor-pointer items-start gap-2 rounded border p-2 hover:border-primary/40">
                <input type="radio" name="chat-project" className="mt-1" checked={(sel === undefined ? pid ?? null : sel) === p.id} data-testid="project-option"
                  data-project={p.id} aria-disabled={choose.isPending} {...pick(p.id)} />
                <span className="min-w-0 flex-1 space-y-1">
                  <span className="block truncate font-medium">{p.title ?? p.id}</span>
                  {(p.builtin || roleLabel(p.role)) && <span className="block text-xs text-muted-foreground">{p.builtin ? "Built in - Corvin's own knowledge" : roleLabel(p.role)}</span>}
                  <span className="flex flex-wrap gap-1"><ClassBadge cls={classOf(p)} /><AccessBadge access={accessOf(p)} subject={p} />
                    {(() => { const w = whereLabel(p, list.data ?? {}); return w.kind === "builtin" ? null : <StorageBadge kind={w.kind} title={p.display_path || p.path} />; })()}</span>
                </span>
              </label>
            ))}
            {sel !== undefined && sel !== (pid ?? null) && (
              <Button size="sm" className="w-full" onClick={() => commit(sel)} aria-disabled={choose.isPending} data-testid="project-menu-use">
                {sel === null ? "Detach the project" : `Use ${projects.find((x) => x.id === sel)?.title ?? sel}`}
              </Button>
            )}
            {list.data && projects.length === 0 && (
              <p className="px-1 text-xs text-muted-foreground" data-testid="project-menu-none">No project is ready yet. <Link className="underline" to="/app/projects">Create one</Link>.</p>
            )}
          </div>
          {error && <p role="alert" className="rounded border border-red-600/40 p-2 text-xs text-red-800 dark:text-red-300" data-testid="project-menu-error">{error}</p>}
          <div className="flex flex-wrap items-center gap-1 border-t pt-2">
            {pid && (
              <>
                <button type="button" onClick={() => { setExplorer(true); setPanel(false); setOpen(false); }} className="inline-flex items-center gap-1 rounded px-2 py-1 text-xs hover:bg-muted" data-testid="project-menu-explorer">
                  <Activity className="h-3.5 w-3.5" aria-hidden /> Explorer
                </button>
                <button type="button" onClick={() => { setPanel(true); setExplorer(false); setOpen(false); }} className="inline-flex items-center gap-1 rounded px-2 py-1 text-xs hover:bg-muted" data-testid="project-menu-changes">
                  <FileDiff className="h-3.5 w-3.5" aria-hidden /> Changes{count > 0 ? ` (${count})` : ""}
                </button>
                <Link to={`/app/projects/${encodeURIComponent(pid)}?tab=structure`} className="inline-flex items-center gap-1 rounded px-2 py-1 text-xs hover:bg-muted" data-testid="project-menu-storage">
                  <FolderOpen className="h-3.5 w-3.5" aria-hidden /> Structure
                </Link>
                <Link to={`/app/projects/${encodeURIComponent(pid)}?tab=settings`} className="inline-flex items-center gap-1 rounded px-2 py-1 text-xs hover:bg-muted" data-testid="project-menu-settings">
                  <Settings className="h-3.5 w-3.5" aria-hidden /> Settings
                </Link>
              </>
            )}
            <Link to="/app/projects" className="ml-auto rounded px-2 py-1 text-xs text-muted-foreground hover:bg-muted" data-testid="project-menu-all">All projects</Link>
          </div>
        </div>
      )}
      {panel && pid && <ChangesPanel key={pid} projectId={pid} title={label} onClose={() => setPanel(false)} />}
      {explorer && pid && <ExplorerPanel key={pid} projectId={pid} title={label} onClose={() => setExplorer(false)} onOpenChanges={() => { setExplorer(false); setPanel(true); }} />}
    </div>
  );
}
