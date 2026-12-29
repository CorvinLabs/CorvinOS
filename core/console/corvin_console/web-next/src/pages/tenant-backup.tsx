/**
 * Tenant Backup & Restore — ADR-0001 (local KB).
 *
 * Grew out of a 2026-12-18 incident: the live tenant got wiped and
 * reinstalled with no tested restore path, only a hand-maintained shell
 * script Claude Code itself could not run (the path-gate hook fail-closes
 * on any write into the live tenant tree, by design).
 *
 * Backup is additive and safe to trigger freely. Restore overwrites live
 * tenant data and is split from restarting the service — two separate
 * confirmations, never one click doing both.
 */
import * as React from "react";
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  CloudUpload,
  History,
  Loader2,
  RotateCcw,
  Save,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { useAuth } from "@/lib/auth";
import { api } from "@/lib/api";
import { askConfirm } from "@/lib/dialogs";

interface BackupInfo {
  at: string;
  commit: string;
  files_changed: number;
}
interface RestoreInfo {
  at: string;
  mode: string;
  ref: string;
  snapshot_path: string;
}
interface StatusResponse {
  configured: boolean;
  repo_url: string | null;
  branch: string;
  last_backup: BackupInfo | null;
  last_restore: RestoreInfo | null;
  repo_cache_present: boolean;
  directories: string[];
}
interface BackupResult {
  ok: boolean;
  changed: boolean;
  commit: string | null;
  files_changed?: number;
}
interface RestoreResult {
  ok: boolean;
  mode: string;
  ref: string;
  dirs_restored: string[];
  snapshot_path: string;
  restart_required: boolean;
  restart_hint: string;
}

function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

export function TenantBackupPage() {
  const { session } = useAuth();
  const csrf = session?.csrf_token ?? "";
  const reAuthToken = session?.fingerprint ?? "";

  const [status, setStatus] = React.useState<StatusResponse | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [loadError, setLoadError] = React.useState<string | null>(null);

  const [repoUrl, setRepoUrl] = React.useState("");
  const [branch, setBranch] = React.useState("main");
  const [savingConfig, setSavingConfig] = React.useState(false);
  const [configError, setConfigError] = React.useState<string | null>(null);

  const [backingUp, setBackingUp] = React.useState(false);
  const [backupError, setBackupError] = React.useState<string | null>(null);
  const [backupResult, setBackupResult] = React.useState<BackupResult | null>(null);

  const [restoreMode, setRestoreMode] = React.useState<"merge" | "full">("merge");
  const [restoreConfirmText, setRestoreConfirmText] = React.useState("");
  const [restoring, setRestoring] = React.useState(false);
  const [restoreError, setRestoreError] = React.useState<string | null>(null);
  const [restoreResult, setRestoreResult] = React.useState<RestoreResult | null>(null);

  const [restarting, setRestarting] = React.useState(false);
  const [restartError, setRestartError] = React.useState<string | null>(null);
  const [restarted, setRestarted] = React.useState(false);

  async function loadStatus() {
    setLoadError(null);
    try {
      const s = await api<StatusResponse>("/tenant-backup/status");
      setStatus(s);
      setRepoUrl(s.repo_url ?? "");
      setBranch(s.branch || "main");
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "Failed to load backup status");
    } finally {
      setLoading(false);
    }
  }

  React.useEffect(() => {
    loadStatus();
  }, []);

  async function handleSaveConfig(e: React.FormEvent) {
    e.preventDefault();
    setSavingConfig(true);
    setConfigError(null);
    try {
      await api("/tenant-backup/config", {
        method: "PUT",
        csrf,
        body: { repo_url: repoUrl.trim(), branch: branch.trim() || "main" },
      });
      await loadStatus();
    } catch (err) {
      setConfigError(err instanceof Error ? err.message : "Could not save config");
    } finally {
      setSavingConfig(false);
    }
  }

  async function handleBackup() {
    setBackingUp(true);
    setBackupError(null);
    setBackupResult(null);
    try {
      const r = await api<BackupResult>("/tenant-backup/backup", { method: "POST", csrf });
      setBackupResult(r);
      await loadStatus();
    } catch (err) {
      setBackupError(err instanceof Error ? err.message : "Backup failed");
    } finally {
      setBackingUp(false);
    }
  }

  const confirmPhrase = "RESTORE";
  const canRestore = restoreConfirmText.trim() === confirmPhrase;

  async function handleRestore() {
    if (!canRestore) return;
    setRestoring(true);
    setRestoreError(null);
    setRestoreResult(null);
    setRestarted(false);
    try {
      const r = await api<RestoreResult>("/tenant-backup/restore", {
        method: "POST",
        csrf,
        body: { confirm: true, mode: restoreMode, re_auth_token: reAuthToken },
      });
      setRestoreResult(r);
      setRestoreConfirmText("");
      await loadStatus();
    } catch (err) {
      setRestoreError(err instanceof Error ? err.message : "Restore failed");
    } finally {
      setRestoring(false);
    }
  }

  async function handleRestart() {
    if (!(await askConfirm("Restart the Corvin service now? Open connections will be cut.", { ok: "Restart" }))) return;
    setRestarting(true);
    setRestartError(null);
    try {
      await api("/tenant-backup/restart-service", {
        method: "POST",
        csrf,
        body: { re_auth_token: reAuthToken },
      });
      setRestarted(true);
    } catch (err) {
      setRestartError(err instanceof Error ? err.message : "Restart failed");
    } finally {
      setRestarting(false);
    }
  }

  if (loading) {
    return (
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading backup status…
      </div>
    );
  }

  return (
    <div className="max-w-2xl space-y-8">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Tenant Backup &amp; Restore</h1>
        <p className="mt-1 text-sm text-muted-foreground">
          Backs up this tenant&apos;s data (skills, config, plugin activation state,
          sessions, …) to a git repo you control, and restores from it. Backing up is
          additive and safe to run any time. Restoring overwrites live data — it always
          snapshots the current state first and never touches the audit chain.
        </p>
      </div>

      {loadError && (
        <div className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-4 text-sm text-destructive">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
          {loadError}
        </div>
      )}

      {/* Config */}
      <Card className="space-y-3 p-4">
        <h2 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
          Backup repository
        </h2>
        <form onSubmit={handleSaveConfig} className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-[1fr_140px]">
            <div className="space-y-1.5">
              <Label className="text-xs">Repository URL</Label>
              <Input
                value={repoUrl}
                onChange={(e) => setRepoUrl(e.target.value)}
                placeholder="https://github.com/<owner>/<repo>"
                className="font-mono text-sm"
              />
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">Branch</Label>
              <Input
                value={branch}
                onChange={(e) => setBranch(e.target.value)}
                placeholder="main"
                className="font-mono text-sm"
              />
            </div>
          </div>
          <p className="text-[11px] text-muted-foreground">
            Only an exact <code className="font-mono">https://github.com/owner/repo</code> URL
            is accepted — this reaches a real <code className="font-mono">git clone</code>, so
            anything else (SSH, a different host, shell-looking strings) is refused.
          </p>
          <div className="flex items-center gap-3">
            <Button type="submit" size="sm" disabled={savingConfig || !repoUrl.trim()}>
              {savingConfig ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
              <span className="ml-1.5">{savingConfig ? "Saving…" : "Save"}</span>
            </Button>
            {status?.configured && (
              <Badge variant="outline" className="text-[10px] text-emerald-600 border-emerald-300">
                configured
              </Badge>
            )}
            {configError && (
              <span className="flex items-center gap-1 text-xs text-destructive">
                <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                {configError}
              </span>
            )}
          </div>
        </form>
      </Card>

      {/* Backup */}
      <Card className="space-y-3 p-4">
        <h2 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
          Backup
        </h2>
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <History className="h-4 w-4 shrink-0" />
          Last backup: {fmtTime(status?.last_backup?.at)}
          {status?.last_backup?.commit && (
            <span className="font-mono text-xs">· {status.last_backup.commit.slice(0, 10)}</span>
          )}
        </div>
        <div className="flex items-center gap-3">
          <Button size="sm" disabled={backingUp || !status?.configured} onClick={() => void handleBackup()}>
            {backingUp ? <Loader2 className="h-4 w-4 animate-spin" /> : <CloudUpload className="h-4 w-4" />}
            <span className="ml-1.5">{backingUp ? "Backing up…" : "Back up now"}</span>
          </Button>
          {backupResult && !backupError && (
            <span className="flex items-center gap-1 text-xs text-emerald-600 dark:text-emerald-400">
              <CheckCircle2 className="h-3.5 w-3.5" />
              {backupResult.changed ? `Pushed — ${backupResult.commit?.slice(0, 10)}` : "No changes to back up"}
            </span>
          )}
          {backupError && (
            <span className="flex items-center gap-1 text-xs text-destructive">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              {backupError}
            </span>
          )}
        </div>
      </Card>

      {/* Restore */}
      <Card className="space-y-3 border-amber-300/50 p-4 dark:border-amber-900/50">
        <h2 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-amber-600 dark:text-amber-400">
          <AlertTriangle className="h-3.5 w-3.5" />
          Restore — overwrites live tenant data
        </h2>
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <History className="h-4 w-4 shrink-0" />
          Last restore: {fmtTime(status?.last_restore?.at)}
          {status?.last_restore && <span className="text-xs">· mode {status.last_restore.mode}</span>}
        </div>

        <div className="flex items-center gap-4 text-sm">
          <label className="flex items-center gap-1.5">
            <input
              type="radio"
              checked={restoreMode === "merge"}
              onChange={() => setRestoreMode("merge")}
            />
            Merge (add/update only)
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="radio"
              checked={restoreMode === "full"}
              onChange={() => setRestoreMode("full")}
            />
            Full mirror (removes live-only extras)
          </label>
        </div>

        <div className="space-y-1.5">
          <Label className="text-xs">
            Type <code className="font-mono">{confirmPhrase}</code> to enable the button
          </Label>
          <Input
            value={restoreConfirmText}
            onChange={(e) => setRestoreConfirmText(e.target.value)}
            placeholder={confirmPhrase}
            className="max-w-[200px] font-mono text-sm"
          />
        </div>

        <div className="flex items-center gap-3">
          <Button
            size="sm"
            variant="destructive"
            disabled={restoring || !canRestore || !status?.configured}
            onClick={() => void handleRestore()}
          >
            {restoring ? <Loader2 className="h-4 w-4 animate-spin" /> : <RotateCcw className="h-4 w-4" />}
            <span className="ml-1.5">{restoring ? "Restoring…" : "Restore"}</span>
          </Button>
          {restoreError && (
            <span className="flex items-center gap-1 text-xs text-destructive">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              {restoreError}
            </span>
          )}
        </div>

        {restoreResult && !restoreError && (
          <div className="space-y-2 rounded-md bg-muted/40 p-3 text-xs">
            <p className="flex items-center gap-1.5 text-emerald-600 dark:text-emerald-400">
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
              Restored {restoreResult.dirs_restored.length} director{restoreResult.dirs_restored.length === 1 ? "y" : "ies"}
              {" "}({restoreResult.mode}). Pre-restore snapshot kept on disk.
            </p>
            <p className="text-muted-foreground">{restoreResult.restart_hint}</p>
            <div className="flex items-center gap-3 pt-1">
              <Button size="sm" variant="outline" disabled={restarting || restarted} onClick={() => void handleRestart()}>
                {restarting ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
                <span className={restarting ? "ml-1.5" : ""}>
                  {restarted ? "Restart triggered" : restarting ? "Restarting…" : "Restart service now"}
                </span>
              </Button>
              {restartError && (
                <span className="flex items-center gap-1 text-destructive">
                  <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                  {restartError}
                </span>
              )}
            </div>
          </div>
        )}
      </Card>

      <p className="text-[11px] text-muted-foreground">
        Covers: <span className="font-mono">{(status?.directories ?? []).join(", ")}</span>. The
        live audit chain (<span className="font-mono">global/forge/audit.jsonl</span>) is never
        part of a backup or a restore, in either mode.
      </p>
    </div>
  );
}
