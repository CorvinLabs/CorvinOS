/**
 * Web access: the hosts fetch steps may read from. Deny by default; this is the only place the list is changed.
 * Shows what the open workflow needs and what is not allowed yet.
 */
import * as React from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { getFetchHosts, putFetchHosts } from "@/lib/api/workflows";

/** Hosts written in the `url:` lines of the workflow's fetch steps. */
export function neededHosts(yaml: string): string[] {
  const hosts = [...yaml.matchAll(/^\s+url:\s*["']?https:\/\/([A-Za-z0-9.-]+)/gm)].map((m) => m[1].toLowerCase());
  return [...new Set(hosts)].sort();
}

export function FetchHostsPanel({ yaml, csrf }: { yaml: string; csrf: string }) {
  const qc = useQueryClient();
  const allowed = useQuery({ queryKey: ["workflow-fetch-hosts"], queryFn: getFetchHosts });
  const [error, setError] = React.useState<string | null>(null);
  const hosts = allowed.data?.hosts ?? [];
  const missing = allowed.data ? neededHosts(yaml).filter((h) => !hosts.includes(h)) : [];
  if (!missing.length && !hosts.length) return null;

  const save = async (next: string[]) => {
    setError(null);
    try {
      await putFetchHosts(next, csrf);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    await qc.invalidateQueries({ queryKey: ["workflow-fetch-hosts"] });
  };

  return (
    <div className="space-y-1.5 border-b border-border p-3 text-xs" data-testid="fetch-hosts-panel">
      <span className="text-[10px] font-medium uppercase tracking-widest text-muted-foreground">Web access</span>
      {missing.map((host) => (
        <div key={host} className="flex items-center justify-between gap-2">
          <span className="min-w-0 truncate text-amber-600 dark:text-amber-400">{host} is not allowed yet</span>
          <Button size="sm" variant="accent" className="h-6 px-2 text-[11px]" aria-label={`Allow ${host}`}
            onClick={() => void save([...hosts, host])}>Allow</Button>
        </div>
      ))}
      {hosts.map((host) => (
        <div key={host} className="flex items-center justify-between gap-2">
          <span className="min-w-0 truncate font-mono text-[11px]">{host}</span>
          <Button size="sm" variant="ghost" className="h-6 px-2 text-[11px]" aria-label={`Remove ${host}`}
            onClick={() => void save(hosts.filter((h) => h !== host))}>Remove</Button>
        </div>
      ))}
      <p className="text-[11px] leading-snug text-muted-foreground">
        Fetch steps of every workflow here may read from these hosts. Anything in the address reaches that host.
      </p>
      {error && <p role="alert" className="text-destructive">{error}</p>}
    </div>
  );
}
