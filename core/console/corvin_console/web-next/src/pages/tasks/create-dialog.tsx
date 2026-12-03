/** Create a work item — the parent picker offers only parents the hierarchy rules allow. */
import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import type { Item, ItemCreateBody, ItemKind, Priority } from "@/lib/api/task-tracking";
import { KIND_META, KIND_ORDER, PARENT_RULES, PRIORITY_META, PRIORITY_ORDER, kindMeta } from "./encodings";

const inputCls = "h-9 w-full rounded-md border bg-background px-2 text-sm";

/** The kinds a project's knowledge base holds; on its board only these are offered, each but an initiative under a parent. */
export const PROJECT_KINDS: ItemKind[] = ["initiative", "epic", "task"];
/** The knowledge base's own hierarchy: an epic under an initiative, a task under an epic (the server refuses anything else). */
const KB_PARENT: Partial<Record<ItemKind, (ItemKind | null)[]>> = { initiative: [null], epic: ["initiative"], task: ["epic"] };

const isKbCard = (i: Item) => (i.external_ref ?? "").startsWith("kb:");
/** The project a KB card belongs to (`kb:<uid>@<project>`, or a legacy `prj-<id>` label), or null. */
const projectOfCard = (i: Item): string | null => {
  if (!isKbCard(i)) return null;
  const at = (i.external_ref ?? "").split("@")[1];
  if (at) return at;
  const l = (i.labels ?? []).find((x) => x.startsWith("prj-"));
  return l ? l.slice(4) : null;
};

/** Whether `p` can be the parent of a new `kind` - decided by the PARENT, not by the board that is open: a KB card takes only the
 *  knowledge base's own hierarchy, and a project's KB card takes nothing else (the server refuses both - REVIEW-0085 N36, N37). */
export function parentFits(kind: ItemKind, p: Item): boolean {
  if (!(PARENT_RULES[kind] ?? []).includes(p.kind)) return false;
  if (!isKbCard(p)) return true;
  const kb = KB_PARENT[kind];
  if (kb) return kb.includes(p.kind);
  return projectOfCard(p) === null;                 // a manual child of the tenant's own KB card stays allowed
}

export function CreateDialog({ open, onOpenChange, items, defaultParent, busy, error, onCreate, project = null, kbBound = false }: {
  open: boolean; onOpenChange: (v: boolean) => void; items: Item[]; defaultParent: Item | null;
  busy: boolean; error: string | null; onCreate: (body: ItemCreateBody) => void;
  /** A knowledge base is bound to this workspace (an initiative / a KB card's epic or task is written there). */
  kbBound?: boolean;
  /** The project whose board this is (its name), or null for the tenant's own board. */
  project?: string | null;
}) {
  const initialKind = (p: Item | null): ItemKind => {
    const k: ItemKind = !p ? "initiative" : p.kind === "initiative" ? "epic" : p.kind === "task" || p.kind === "issue" || p.kind === "proposal" ? "subtask" : "task";
    return project && !PROJECT_KINDS.includes(k) ? "task" : k;
  };
  const [kind, setKind] = useState<ItemKind>(initialKind(defaultParent));
  const [parent, setParent] = useState<string>(defaultParent?.id ?? "");
  const [title, setTitle] = useState("");
  const [priority, setPriority] = useState<Priority>("medium");
  const [deadline, setDeadline] = useState("");
  const [assignee, setAssignee] = useState("");
  const [description, setDescription] = useState("");

  useEffect(() => {
    if (open) {
      setKind(initialKind(defaultParent));
      setParent(defaultParent?.id ?? "");
      setTitle(""); setPriority("medium"); setDeadline(""); setAssignee(""); setDescription("");
    }
  }, [open, defaultParent]);

  const allowed = (project ? KB_PARENT[kind] : undefined) ?? PARENT_RULES[kind];
  // a task in a project's knowledge base has no children: say so instead of turning the request into another item - on its own
  // board and from any other view (REVIEW-0084 N33, REVIEW-0085 N37)
  const parentProject = defaultParent ? projectOfCard(defaultParent) : null;
  const noChildren = !!defaultParent && (!!project || parentProject !== null) && !["initiative", "epic"].includes(defaultParent.kind);
  const parents = useMemo(() => items.filter((i) => !i.deleted_at && allowed.includes(i.kind) && parentFits(kind, i)), [items, allowed, kind]);
  // Switching the kind can make the chosen parent invalid — drop it rather than
  // keep an id the select cannot show (which left Create stuck disabled).
  useEffect(() => {
    if (parent && !parents.some((p) => p.id === parent)) setParent("");
  }, [parent, parents]);
  // in a project's knowledge base only an initiative stands alone; an epic needs its initiative, a task its epic
  const parentOk = parent ? parents.some((p) => p.id === parent) : allowed.includes(null) && (!project || kind === "initiative");
  const kinds = project ? KIND_ORDER.filter((k) => PROJECT_KINDS.includes(k)) : KIND_ORDER;
  const article = /^[aeiou]/i.test(KIND_META[kind].label) ? "An" : "A";

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>New item</DialogTitle>
          <DialogDescription data-testid="create-target">{project
            ? `Saved to ${project}'s knowledge base and recorded in the audit log.`
            : kbBound ? "Saved to the task store - an initiative, or an epic or task under a knowledge-base card, to this workspace's knowledge base - and recorded in the audit log."
            : "Saved to the task store and recorded in the audit log."}</DialogDescription>
        </DialogHeader>
        {noChildren ? (
          <div className="space-y-3">
            <p className="text-sm" data-testid="create-no-children">A {kindMeta(defaultParent!.kind).label.toLowerCase()} in {project ?? parentProject}'s knowledge base has no children. Add a task to its epic instead.</p>
            <DialogFooter><Button variant="outline" onClick={() => onOpenChange(false)}>Close</Button></DialogFooter>
          </div>
        ) : (
        <form className="space-y-3" onSubmit={(e) => {
          e.preventDefault();
          if (!title.trim() || !parentOk) return;
          onCreate({
            kind, title: title.trim(), parent_id: parent || null, priority,
            deadline: deadline || null, assignee: assignee.trim() || null, description: description.trim() || null,
          });
        }}>
          <div className="grid grid-cols-2 gap-3">
            <label className="space-y-1 text-xs text-muted-foreground">Kind
              <select aria-label="Kind" className={inputCls} value={kind} onChange={(e) => setKind(e.target.value as ItemKind)}>
                {kinds.map((k) => <option key={k} value={k}>{KIND_META[k].label}</option>)}
              </select>
            </label>
            <label className="space-y-1 text-xs text-muted-foreground">Parent
              <select aria-label="Parent" className={inputCls} value={parent} onChange={(e) => setParent(e.target.value)}>
                {allowed.includes(null) && (!project || kind === "initiative") ? <option value="">None (top level)</option> : <option value="">Choose a parent…</option>}
                {parents.map((p) => <option key={p.id} value={p.id}>{kindMeta(p.kind).label}: {p.title}</option>)}
              </select>
            </label>
          </div>
          <label className="block space-y-1 text-xs text-muted-foreground">Title
            <input aria-label="New item title" className={inputCls} value={title} maxLength={200} autoFocus
              onChange={(e) => setTitle(e.target.value)} />
          </label>
          <div className="grid grid-cols-3 gap-3">
            <label className="space-y-1 text-xs text-muted-foreground">Priority
              <select aria-label="New item priority" className={inputCls} value={priority} onChange={(e) => setPriority(e.target.value as Priority)}>
                {PRIORITY_ORDER.map((p) => <option key={p} value={p}>{PRIORITY_META[p].label}</option>)}
              </select>
            </label>
            <label className="space-y-1 text-xs text-muted-foreground">Deadline
              <input aria-label="New item deadline" type="date" className={inputCls} value={deadline} onChange={(e) => setDeadline(e.target.value)} />
            </label>
            <label className="space-y-1 text-xs text-muted-foreground">Assignee{project ? " (team member's GitHub login)" : ""}
              <input aria-label="New item assignee" className={inputCls} value={assignee} maxLength={48}
                placeholder="optional" title="For a knowledge-base item: the GitHub login of a team member of that knowledge base (Team view)"
                onChange={(e) => setAssignee(e.target.value)} />
            </label>
          </div>
          <label className="block space-y-1 text-xs text-muted-foreground">Description
            <textarea aria-label="New item description" rows={3} className="w-full rounded-md border bg-background px-2 py-1.5 text-sm"
              value={description} maxLength={8000} onChange={(e) => setDescription(e.target.value)} />
          </label>
          {!parentOk && <p className="text-xs text-destructive">{article} {KIND_META[kind].label.toLowerCase()} needs a parent.</p>}
          {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" disabled={busy || !title.trim() || !parentOk}>Create</Button>
          </DialogFooter>
        </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
