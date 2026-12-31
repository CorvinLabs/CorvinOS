/** Small pieces shared by the Child Safety page and its component files. */
import * as React from "react";
import { cn } from "@/lib/utils";

export const label = "text-xs font-medium text-muted-foreground";
export const field = "rounded-md border border-border bg-card px-2 py-1 text-sm";
export const msg = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function Notice({ kind, children }: { kind: "error" | "ok" | "info"; children: React.ReactNode }) {
  return (
    <div role={kind === "error" ? "alert" : "status"} className={cn("rounded-md border px-3 py-2 text-sm",
      kind === "error" && "border-destructive/50 bg-destructive/10 text-destructive",
      kind === "ok" && "border-emerald-500/40 bg-emerald-500/10",
      kind === "info" && "border-border bg-muted/40")}>
      {children}
    </div>
  );
}
