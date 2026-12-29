/**
 * Storage — every office file of this tenant in one place: documents, spreadsheets, presentations, Paint drawings
 * and uploaded files. Folders, search, stars and a trash; any file opens in the app that can read it.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  File as FileIcon, FileSpreadsheet, FileText, Folder, FolderPlus, HardDrive, Loader2, Palette, Presentation, Star,
  Trash2, Upload,
} from "lucide-react";
import { useAuth } from "@/lib/auth";
import * as office from "@/lib/api/office";
import * as docs from "@/lib/api/documents";
import * as sheets from "@/lib/api/sheets";
import * as slides from "@/lib/api/slides";
import { askConfirm, askText } from "@/lib/dialogs";
import { cn } from "@/lib/utils";

const field = "rounded-md border border-border bg-card px-2 py-1 text-xs";
const ICON = { doc: FileText, wb: FileSpreadsheet, deck: Presentation, drawing: Palette, file: FileIcon } as const;
const TINT = { doc: "text-sky-400", wb: "text-emerald-400", deck: "text-orange-400", drawing: "text-fuchsia-400", file: "text-muted-foreground" } as const;
const VIEWS = [["folder", "My files"], ["all", "All files"], ["starred", "Starred"], ["trash", "Trash"]] as const;

const sizeText = (n: number) => (n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${Math.round(n / 1024)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`);
const dateText = (seconds: number) => new Date(seconds * 1000).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });

export function StoragePage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [view, setView] = React.useState<string>("folder");
  const [folder, setFolder] = React.useState<string | null>(null);
  const [q, setQ] = React.useState("");
  const [kind, setKind] = React.useState("");
  const [busy, setBusy] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [over, setOver] = React.useState(false);
  const query = useQuery({
    queryKey: ["office", "list", view, folder, q, kind],
    queryFn: () => office.list({ view, folder: view === "folder" ? folder : null, q, kind }),
    refetchInterval: 4000,
  });
  const data = query.data;
  const folders = data?.folders ?? [];

  const run = async <T,>(label: string, work: () => Promise<T>): Promise<T | undefined> => {
    setBusy(label);
    setError(null);
    try {
      return await work();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return undefined;
    } finally {
      setBusy(null);
      await qc.invalidateQueries({ queryKey: ["office"] });
    }
  };

  const openItem = (item: office.Item, app = office.appsFor(item)[0]) => {
    if (!app) return void office.download(item).catch((e) => setError(String(e.message ?? e)));
    void run("Opening", async () => {
      const made = await office.openIn(item.id, app, csrf);
      navigate(office.appPath(app, made.id));
    });
  };
  const uploadAll = (files: FileList | null) => {
    if (!files?.length) return;
    void run("Uploading", async () => {
      for (const file of Array.from(files)) await office.upload(file, view === "folder" ? folder : null, csrf);
    });
  };
  const create = (what: string) => {
    if (what === "folder") {
      void askText("Folder name", "", { maxLength: 120 }).then((name) =>
        name && run("Creating", () => office.createFolder(name, view === "folder" ? folder : null, csrf)));
      return;
    }
    void run("Creating", async () => {
      let item: string;
      let app: office.AppName;
      if (what === "doc") { const d = await docs.createDocument("Untitled document", "blank", "en", csrf); item = `doc:${d.doc_id}`; app = "documents"; }
      else if (what === "wb") { const w = await sheets.createWorkbook("Untitled spreadsheet", "blank", "en", csrf); item = `wb:${w.wb_id}`; app = "sheets"; }
      else { const d = await slides.createDeck("Untitled presentation", csrf); item = `deck:${d.deck_id}`; app = "slides"; }
      if (view === "folder" && folder) await office.move(item, folder, csrf);
      navigate(office.appPath(app, item.split(":")[1]));
    });
  };
  const rename = (id: string, current: string, isFolder = false) => {
    void askText("New name", current, { maxLength: isFolder ? 120 : 200 }).then((name) =>
      name && name !== current && run("Renaming", () => (isFolder ? office.renameFolder(id, name, csrf) : office.rename(id, name, csrf))));
  };
  const moveTo = (id: string, target: string) => void run("Moving", () => office.move(id, target || null, csrf));
  const dropOn = (target: string | null) => (e: React.DragEvent) => {
    const id = e.dataTransfer.getData("text/x-office-item");
    if (!id || id === target) return;
    e.preventDefault();
    e.stopPropagation();
    moveTo(id, target ?? "");
  };
  const allowDrop = (e: React.DragEvent) => e.dataTransfer.types.includes("text/x-office-item") && e.preventDefault();

  const folderPath = (f: office.Folder): string => {
    const parent = folders.find((p) => p.id === f.parent);
    return parent ? `${folderPath(parent)} / ${f.name}` : f.name;
  };
  const shownFolders = view === "folder" && !q && !kind ? folders.filter((f) => (f.parent ?? null) === folder) : [];
  const empty = !query.isLoading && !data?.items.length && !shownFolders.length;

  return (
    <div className="space-y-3"
      onDragOver={(e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setOver(true); } }}
      onDragLeave={() => setOver(false)}
      onDrop={(e) => { if (e.dataTransfer.files.length) { e.preventDefault(); setOver(false); uploadAll(e.dataTransfer.files); } }}>
      <header className="flex flex-wrap items-center gap-2">
        <h1 className="flex items-center gap-2 text-xl font-semibold"><HardDrive className="h-5 w-5 text-accent" />Storage</h1>
        <span className="flex-1" />
        {busy && <span className="flex items-center gap-1 text-xs text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />{busy}</span>}
        <input aria-label="Search storage" placeholder="Search all files…" className={cn(field, "w-56")} value={q} onChange={(e) => setQ(e.target.value)} />
        <select aria-label="File type" className={field} value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="">All types</option>
          {Object.entries(office.KIND_LABEL).map(([v, l]) => <option key={v} value={v}>{l}s</option>)}
        </select>
        <select aria-label="New" className={field} value="" onChange={(e) => create(e.target.value)}>
          <option value="" disabled>New…</option>
          <option value="folder">Folder</option><option value="doc">Document</option>
          <option value="wb">Spreadsheet</option><option value="deck">Presentation</option>
        </select>
        <label className={cn(field, "flex cursor-pointer items-center gap-1 hover:border-accent")}>
          <Upload className="h-3.5 w-3.5" />Upload
          <input type="file" multiple className="sr-only" aria-label="Upload files" onChange={(e) => { uploadAll(e.target.files); e.target.value = ""; }} />
        </label>
      </header>

      <div role="tablist" className="flex flex-wrap gap-1 border-b border-border">
        {VIEWS.map(([v, label]) => (
          <button key={v} role="tab" aria-selected={view === v} onClick={() => { setView(v); setFolder(null); }}
            className={cn("border-b-2 px-3 py-1 text-sm", view === v ? "border-accent text-accent" : "border-transparent")}>{label}</button>
        ))}
      </div>

      {view === "folder" && !q && (
        <nav aria-label="Folder path" className="flex flex-wrap items-center gap-1 text-xs">
          <button className="hover:text-accent" onClick={() => setFolder(null)} onDragOver={allowDrop} onDrop={dropOn(null)}>My files</button>
          {data?.path.map((p) => (
            <React.Fragment key={p.id}>
              <span className="text-muted-foreground">/</span>
              <button className="hover:text-accent" onClick={() => setFolder(p.id)} onDragOver={allowDrop} onDrop={dropOn(p.id)}>{p.name}</button>
            </React.Fragment>
          ))}
        </nav>
      )}
      {(error || query.error) && <p role="alert" className="text-xs text-destructive">{error ?? (query.error as Error).message}</p>}

      {shownFolders.length > 0 && (
        <ul className="flex flex-wrap gap-2">
          {shownFolders.map((f) => (
            <li key={f.id} className="group flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2"
              onDragOver={allowDrop} onDrop={dropOn(f.id)}>
              <button className="flex items-center gap-2 text-sm hover:text-accent" onClick={() => setFolder(f.id)}>
                <Folder className="h-4 w-4 text-accent" />{f.name}
              </button>
              <button className="text-xs text-muted-foreground hover:text-accent" onClick={() => rename(f.id, f.name, true)}>Rename</button>
              <button className="text-xs text-muted-foreground hover:text-destructive" aria-label={`Remove folder ${f.name}`}
                title="The folder goes; its files move up one level"
                onClick={() => void run("Removing", () => office.removeFolder(f.id, csrf))}>Remove</button>
            </li>
          ))}
        </ul>
      )}

      <div className={cn("overflow-x-auto rounded-lg border", over ? "border-accent bg-accent/5" : "border-border")}>
        <table className="w-full text-sm">
          <thead className="border-b border-border text-left text-xs text-muted-foreground">
            <tr><th className="w-8" /><th className="py-2">Name</th><th>Type</th><th>Size</th><th>Changed</th><th className="pr-3 text-right">Actions</th></tr>
          </thead>
          <tbody>
            {data?.items.map((item) => {
              const Icon = ICON[item.kind];
              const apps = office.appsFor(item);
              return (
                <tr key={item.id} data-testid="storage-item" draggable={view !== "trash"}
                  onDragStart={(e) => e.dataTransfer.setData("text/x-office-item", item.id)}
                  className="border-b border-border/50 last:border-0 hover:bg-muted/40">
                  <td className="pl-2">
                    {view !== "trash" && (
                      <button aria-label={item.starred ? `Unstar ${item.name}` : `Star ${item.name}`} aria-pressed={item.starred}
                        onClick={() => void run("Saving", () => office.star(item.id, !item.starred, csrf))}>
                        <Star className={cn("h-3.5 w-3.5", item.starred ? "fill-accent text-accent" : "text-muted-foreground/50")} />
                      </button>
                    )}
                  </td>
                  <td className="py-1.5">
                    <button className="flex items-center gap-2 text-left hover:text-accent" disabled={view === "trash"} onClick={() => openItem(item)}>
                      <Icon className={cn("h-4 w-4 shrink-0", TINT[item.kind])} />
                      <span className="max-w-[28rem] truncate">{item.name}</span>
                    </button>
                  </td>
                  <td className="text-xs text-muted-foreground">{office.KIND_LABEL[item.kind]} .{item.extension}</td>
                  <td className="text-xs text-muted-foreground">{sizeText(item.size)}</td>
                  <td className="text-xs text-muted-foreground">{dateText(item.updated_at)}</td>
                  <td className="space-x-1 whitespace-nowrap pr-2 text-right">
                    {view === "trash" ? (
                      <>
                        <button className={field} onClick={() => void run("Restoring", () => office.restore(item.id, csrf))}>Restore</button>
                        <button className={cn(field, "text-destructive")} onClick={() => {
                          void askConfirm(`Delete "${item.name}" for good?`, { detail: "This cannot be undone.", ok: "Delete forever" }).then((yes) =>
                            yes && run("Deleting", () => office.deleteForever(item.id, csrf)));
                        }}>Delete forever</button>
                      </>
                    ) : (
                      <>
                        {(apps.length > 1 || (item.kind === "file" && apps.length === 1)) && (
                          <select aria-label={`Open ${item.name} in`} className={field} value="" onChange={(e) => openItem(item, e.target.value as office.AppName)}>
                            <option value="" disabled>Open in…</option>
                            {apps.map((a) => <option key={a} value={a}>{office.APP_LABEL[a]}</option>)}
                          </select>
                        )}
                        <select aria-label={`Actions for ${item.name}`} className={field} value="" onChange={(e) => {
                          const what = e.target.value;
                          if (what === "rename") rename(item.id, item.name);
                          else if (what === "copy") void run("Copying", () => office.duplicate(item.id, csrf));
                          else if (what === "trash") void run("Moving to trash", () => office.trash(item.id, csrf));
                          else if (what.startsWith("to:")) moveTo(item.id, what.slice(3));
                          else if (what.startsWith("get")) void run("Downloading", () => office.download(item, what.slice(4)));
                        }}>
                          <option value="" disabled>More…</option>
                          <option value="get:">Download</option>
                          {item.kind === "doc" && <option value="get:pdf">Download as PDF</option>}
                          {item.kind === "wb" && <option value="get:csv">Download as CSV</option>}
                          <option value="rename">Rename</option>
                          {item.kind !== "drawing" && <option value="copy">Make a copy</option>}
                          <optgroup label="Move to">
                            {item.folder && <option value="to:">My files</option>}
                            {folders.filter((f) => f.id !== item.folder).map((f) => <option key={f.id} value={`to:${f.id}`}>{folderPath(f)}</option>)}
                          </optgroup>
                          <option value="trash">Move to trash</option>
                        </select>
                      </>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {empty && (
          <p className="flex items-center justify-center gap-2 p-8 text-sm text-muted-foreground">
            {view === "trash" ? <><Trash2 className="h-4 w-4" />The trash is empty.</>
              : <><FolderPlus className="h-4 w-4" />Nothing here yet. Create a file or drop one onto this page.</>}
          </p>
        )}
      </div>
    </div>
  );
}
