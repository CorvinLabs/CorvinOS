/** What the office pages share: which file is open, and saves that never lose or reorder anything. */
import * as React from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { ApiError } from "@/lib/api/client";
import { readPref, storePref } from "@/components/chat/PanelChat";

/**
 * The open file: from a link (`?doc=<id>`), else the one worked on last, else the newest.
 *
 * `known` is the server's list, null until it has been read since the page opened (a cached list does not know a file
 * that was just made in Storage). A file that leaves the list, or that the server does not have, is left.
 */
export function useOpenFile(param: string, prefKey: string, known: string[] | null, error: unknown) {
  const [params, setParams] = useSearchParams();
  const asked = params.get(param);
  const [id, setId] = React.useState<string | null>(() => asked ?? (readPref(prefKey) || null));
  const seen = React.useRef<string | null>(null);

  const open = React.useCallback((next: string | null) => {
    seen.current = null;
    storePref(prefKey, next ?? "");
    setId(next || null);
  }, [prefKey]);

  // The link is used once: later choices and a reload must not go back to it.
  React.useEffect(() => {
    if (!asked) return;
    open(asked);
    setParams((all) => { const rest = new URLSearchParams(all); rest.delete(param); return rest; }, { replace: true });
  }, [asked, open, param, setParams]);

  const missing = error instanceof ApiError && error.status === 404;
  React.useEffect(() => {
    if (!known || asked) return;
    if (id && known.includes(id)) { seen.current = id; return; }
    if (!id || missing || seen.current === id) open(known.find((k) => k !== id) ?? null);
  }, [known, id, missing, asked, open]);
  return [id, open] as const;
}

/** Runs the changes of a page one after the other, and never lets an older answer replace a newer one. */
export function useSaver<T extends { version: number }>(keyOf: (file: T) => QueryKey, listKey: QueryKey) {
  const qc = useQueryClient();
  const [busy, setBusy] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const queue = React.useRef<Promise<unknown>>(Promise.resolve());
  const keys = React.useRef({ keyOf, listKey });
  keys.current = { keyOf, listKey };

  /** Resolves to the new state, `true` when there is none, and `undefined` when it failed. */
  const run = React.useCallback((label: string, work: () => Promise<T | void>): Promise<T | true | undefined> => {
    const next = queue.current.then(async () => {
      setBusy(label);
      setError(null);
      try {
        const made = await work();
        if (made) qc.setQueryData<T>(keys.current.keyOf(made), (old) => newer(old, made));
        await qc.invalidateQueries({ queryKey: keys.current.listKey });
        return made || (true as const);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
        return undefined;
      } finally {
        setBusy(null);
      }
    });
    queue.current = next;
    return next;
  }, [qc]);
  return { run, busy, error, setError };
}

/** A poll that was asked before a save can be answered after it. */
export const newer = <T extends { version: number }>(held: T | undefined, got: T): T => (held && held.version > got.version ? held : got);
