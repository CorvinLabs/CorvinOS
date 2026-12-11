/**
 * Join a project (ADR-2343): a teammate's one step. Choose or drop the project file, or paste the repository's address; the server
 * clones it, registers it and puts its tasks on the board. On success the project opens - there is nothing else to set up.
 */
import { useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { FileDown } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ApiError } from "@/lib/api/client";
import { joinProject } from "@/lib/api/projects";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";
import { explain } from "./wizard";
import { joinBody, reasonOf } from "./team-logic";

const MAX_FILE = 64 * 1024;

export function JoinDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  const [busy, setBusy] = useState(false);
  return (
    <Dialog open={open} onOpenChange={(o) => { if (!busy) onOpenChange(o); }}>
      {open && <JoinBody onClose={() => onOpenChange(false)} setBusy={setBusy} />}
    </Dialog>
  );
}

function JoinBody({ onClose, setBusy }: { onClose: () => void; setBusy: (b: boolean) => void }) {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const qc = useQueryClient();
  const navigate = useNavigate();
  const fileRef = useRef<HTMLInputElement>(null);
  const [address, setAddress] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [over, setOver] = useState(false);
  const openProject = (id: string, notice: string) => {
    onClose();
    navigate(`/app/projects/${encodeURIComponent(id)}`, { state: { notice } });
  };
  const join = useMutation({
    mutationFn: (body: { url: string } | { project_file: string }) => { setBusy(true); setError(null); return joinProject(body, csrf); },
    onSettled: () => setBusy(false),
    onSuccess: (r) => {
      void qc.invalidateQueries({ queryKey: ["projects", "list"] });
      void qc.invalidateQueries({ queryKey: ["task-tracking"] });
      openProject(r.project.id, ["You have the project. Its tasks are on the Tasks board and its knowledge is in the Knowledge Graph.", ...r.warnings].join(" "));
    },
    onError: (e) => {
      const id = e instanceof ApiError && reasonOf(e) === "already_joined" ? (e.detail as { detail: { project_id?: string } }).detail.project_id : null;
      if (id) openProject(id, "This project is already in your list. Use Sync with team to get the newest state.");
      else setError(explain(e));
    },
  });
  const take = async (f: File | undefined) => {
    if (!f) return;
    if (f.size > MAX_FILE) { setError("This file is too large to be a Corvin project file. A project bundle (.zip) goes into Import project."); return; }
    const body = joinBody("", await f.text());
    if (body) join.mutate(body);
  };
  const typed = joinBody(address, null);
  return (
    <DialogContent className="sm:max-w-lg" data-testid="join-dialog">
      <DialogHeader>
        <DialogTitle>Join a project</DialogTitle>
        <DialogDescription>Get a project from your team: code, knowledge base and tasks. It then shows everywhere in your Corvin.</DialogDescription>
      </DialogHeader>
      <input ref={fileRef} type="file" accept=".yaml,.yml" className="sr-only" tabIndex={-1} aria-label="Project file" data-testid="join-file"
        onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; void take(f); }} />
      {join.isPending ? (
        <p role="status" className="py-6 text-center text-sm" data-testid="join-running">Getting the project… this can take a minute.</p>
      ) : (
        <>
          <button type="button" onClick={() => fileRef.current?.click()} data-testid="join-drop"
            onDragOver={(e) => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)}
            onDrop={(e) => { e.preventDefault(); setOver(false); void take(e.dataTransfer.files?.[0]); }}
            className={cn("flex w-full flex-col items-center gap-2 rounded-lg border border-dashed p-6 text-sm hover:bg-muted", over && "bg-muted")}>
            <FileDown className="h-6 w-6 text-muted-foreground" aria-hidden />
            <span className="font-medium">Choose the project file, or drop it here</span>
            <span className="text-xs text-muted-foreground">It is called something like my-project.corvin.yaml</span>
          </button>
          <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); if (typed) join.mutate(typed); }}>
            <label className="block text-sm">Or paste the repository&apos;s address
              <input className="mt-1 w-full rounded border bg-background px-2 py-1 font-mono text-sm" value={address} maxLength={500} data-testid="join-address"
                onChange={(e) => { setAddress(e.target.value); setError(null); }} placeholder="https://github.com/team/project.git" />
            </label>
            <div className="flex justify-end gap-2">
              <Button size="sm" type="button" variant="ghost" onClick={onClose}>Cancel</Button>
              <Button size="sm" type="submit" disabled={!typed} data-testid="join-submit">Join</Button>
            </div>
          </form>
        </>
      )}
      {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300" data-testid="join-error">{error}</p>}
    </DialogContent>
  );
}
