/**
 * Verify: a real trial run plus independent reviewers, with repairs in between. The job runs on the server and
 * survives closing the page; this panel starts it, follows it and shows what was proven and what was not.
 */
import * as React from "react";
import { Loader2 } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { cancelVerify, getVerify, putWorkflowYaml, startVerify } from "@/lib/api/workflows";

export function VerifyPanel({ wid, csrf }: { wid: string; csrf: string }) {
  const qc = useQueryClient();
  const key = ["workflow-verify", wid];
  const state = useQuery({
    queryKey: key,
    queryFn: () => getVerify(wid),
    refetchInterval: (q) => (q.state.data?.running ? 2000 : false),
  });
  const [error, setError] = React.useState<string | null>(null);
  const running = !!state.data?.running;

  // The check may have repaired the workflow and stored an acceptance case: show both when it ends.
  const wasRunning = React.useRef(false);
  React.useEffect(() => {
    if (wasRunning.current && !running) {
      void qc.invalidateQueries({ queryKey: ["workflow", wid] });
      void qc.invalidateQueries({ queryKey: ["workflow-readiness", wid] });
    }
    wasRunning.current = running;
  }, [running, qc, wid]);

  const act = async (work: () => Promise<unknown>) => {
    setError(null);
    try {
      await work();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    await qc.invalidateQueries({ queryKey: key });
  };

  const result = state.data?.result;
  const restore = async (yaml: string) => {
    await putWorkflowYaml(wid, yaml, csrf);
    await qc.invalidateQueries({ queryKey: ["workflow", wid] });
  };

  return (
    <div className="space-y-2 border-b border-border p-3 text-xs" data-testid="verify-panel">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[10px] font-medium uppercase tracking-widest text-muted-foreground">Verify</span>
        {running ? (
          <Button size="sm" variant="outline" className="h-6 px-2 text-[11px]" data-testid="verify-stop"
            onClick={() => void act(() => cancelVerify(wid, csrf))}>Stop</Button>
        ) : (
          <Button size="sm" variant="accent" className="h-6 px-2 text-[11px]" data-testid="verify-start"
            disabled={state.isLoading} onClick={() => void act(() => startVerify(wid, csrf))}>Verify</Button>
        )}
      </div>
      <p className="text-[11px] leading-snug text-muted-foreground">
        Runs the workflow for real on a small sample, lets independent reviewers look for defects and repairs what they
        find. Sends nothing and writes nothing. Uses several model calls.
      </p>
      {(error ?? state.data?.error) && <p role="alert" className="text-destructive">{error ?? state.data?.error}</p>}
      {running && (
        <div data-testid="verify-progress">
          <p className="flex items-center gap-1"><Loader2 className="h-3 w-3 animate-spin" />Checking…</p>
          <ul className="mt-1 text-[11px] text-muted-foreground">
            {state.data?.log.map((line, i) => <li key={i}>{line}</li>)}
          </ul>
        </div>
      )}
      {!running && result && (
        <div className="space-y-2" data-testid="verify-result">
          <p className={cn("font-medium", result.verified && state.data?.current && "text-emerald-600 dark:text-emerald-400")}>
            {!state.data?.current
              ? "Changed since the last check - verify again."
              : !result.verified ? "Not verified."
                : result.unproven.length ? "Verified, except for the steps that were not tried."
                  : "Verified by a real trial run and the reviewers."}
          </p>
          {!result.verified && result.reason && <p className="break-words">{result.reason}</p>}
          {result.findings.length > 0 && (
            <ul className="list-disc space-y-1 pl-4">
              {result.findings.map((f, i) => (
                <li key={i} className={cn("break-words", !f.blocking && "text-muted-foreground")}>{!f.blocking && "Remark - "}{f.step && <code className="font-mono">{f.step}: </code>}{f.problem}</li>
              ))}
            </ul>
          )}
          {result.unproven.length > 0 && (
            <p className="text-amber-600 dark:text-amber-400">
              Not tried (they write, use a connector, need such a step, or their branch was not taken): {result.unproven.join(", ")}
            </p>
          )}
          {result.access && <p className="whitespace-pre-line text-muted-foreground">{result.access}</p>}
          {result.proposed_yaml && (
            <p>
              The findings and the access above belong to a repaired draft. It is not proven, so it was not applied.{" "}
              <button className="text-accent underline" data-testid="verify-use-proposal"
                onClick={() => void act(() => restore(result.proposed_yaml!))}>Use the improved draft</button>
            </p>
          )}
          {result.changed && result.previous_yaml && state.data?.current && (
            <p>
              The workflow was repaired in {result.rounds.length} round(s).{" "}
              <button className="text-accent underline" data-testid="verify-restore"
                onClick={() => void act(() => restore(result.previous_yaml!))}>Restore the version before</button>
            </p>
          )}
        </div>
      )}
    </div>
  );
}
