/** Sentences of the Team card and the Join dialog (team-card.tsx, join-dialog.tsx); pure, unit-tested. */
import type { ApiError } from "@/lib/api/client";
import type { RepositoryState, SaveResult, SyncResult } from "@/lib/api/projects";

const n = (k: number, one: string, many = `${one}s`) => `${k} ${k === 1 ? one : many}`;

export function reasonOf(e: ApiError): string | null {
  const d = (e.detail as { detail?: { reason_class?: unknown } } | undefined)?.detail;
  return typeof d?.reason_class === "string" ? d.reason_class : null;
}

export function stateSentence(r: RepositoryState): string {
  if (r.note) return "This folder's repository is not one Corvin can save into.";
  if (!r.has_repository) return "This project is not in a repository yet. Save puts everything into one.";
  if (!r.one_repository) return "The knowledge base and the tasks are still in a second, hidden repository. Save joins them with the project, history included.";
  const open = r.unsaved > 0 ? `${n(r.unsaved, "file")} not saved yet` : null;
  if (!r.remote) return open ? `${open}.` : "Everything is saved in this project's repository.";
  if (!r.confirmed) return "Not shared yet: sync uploads it for the first time.";
  const up = r.ahead ? `${n(r.ahead, "commit")} not uploaded yet` : null;
  return open || up ? `${[open, up].filter(Boolean).join(", ")}.` : "Everything is saved and uploaded.";
}

function leftOut(r: SaveResult): string {
  return r.left_out.length ? ` Left out: ${r.left_out.map((x) => `${x.path} (${x.reason})`).join("; ")}.` : "";
}

export function savedSentence(r: SaveResult): string {
  const parts: string[] = [];
  if (r.joined_commits) parts.push(`Knowledge base and tasks are now in the project's repository, with their history (${n(r.joined_commits, "commit")}).`);
  parts.push(r.files ? `Saved ${n(r.files, "file")}.` : "Nothing else to save.");
  return parts.join(" ") + leftOut(r);
}

export function syncedSentence(r: SyncResult): string {
  const did = [r.uploaded ? `uploaded ${n(r.uploaded, "commit")}` : null, r.received ? "received your team's changes" : null].filter(Boolean);
  const head = did.length ? `Synced: ${did.join(", ")}.` : "Synced: nothing new on either side.";
  return head + leftOut(r) + (r.warnings.length ? ` ${r.warnings.join(" ")}` : "");
}

/** What a person dropped or pasted into Join: the text of a project file, or an address. */
export function joinBody(address: string, fileText: string | null): { url: string } | { project_file: string } | null {
  if (fileText !== null) return { project_file: fileText };
  return address.trim() ? { url: address.trim() } : null;
}
