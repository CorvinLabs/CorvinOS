import { useEffect } from "react";
import { subscribeTurnEnd } from "@/lib/chat-registry";

/** Runs a query's `refetch` when a chat turn ends. A turn may have installed a generated panel or enabled a plugin;
 *  the sidebar reads both from cached queries and would otherwise show them only at the next poll or stale window. */
export function useRefetchOnTurnEnd(refetch: () => Promise<unknown>): void {
  useEffect(() => subscribeTurnEnd(() => { void refetch(); }), [refetch]);
}
