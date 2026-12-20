import { Loader2, Volume2 } from "lucide-react";
import { AudioPlayer } from "@/components/AudioPlayer";
import type { RecapEntry } from "@/lib/task-recaps";

/** The voice summary of a task, directly under its answer: text and player. */
export function TaskRecapCard({ entry }: { entry: RecapEntry }) {
  if (entry.state === "pending") {
    return (
      <p
        data-testid="task-recap-pending"
        role="status"
        className="mt-2 flex items-center gap-1.5 text-[11px] text-muted-foreground"
      >
        <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
        Voice summary is being prepared…
      </p>
    );
  }
  const { summary } = entry;
  return (
    <div data-testid="task-recap" className="mt-3 rounded-md border border-border/60 bg-muted/30 px-3 py-2">
      <div className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
        <Volume2 className="h-3 w-3" aria-hidden />
        Voice summary
      </div>
      <p className="text-sm leading-relaxed" lang={summary.lang ?? undefined}>{summary.text}</p>
      {summary.audio_url ? (
        <AudioPlayer src={summary.audio_url} className="mt-2" />
      ) : (
        <p data-testid="task-recap-audio-pending" role="status" className="mt-2 flex items-center gap-1.5 text-[11px] text-muted-foreground">
          <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
          Audio is being generated…
        </p>
      )}
    </div>
  );
}
