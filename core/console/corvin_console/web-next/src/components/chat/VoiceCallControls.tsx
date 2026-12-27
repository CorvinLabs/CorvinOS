import { Mic, MicOff, Phone, PhoneOff } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { VoiceCallPhase } from "@/lib/useVoiceCall";

const LABEL: Record<Exclude<VoiceCallPhase, "off">, string> = {
  connecting: "Connecting…",
  listening: "Listening",
  hearing: "Hearing you…",
  thinking: "Thinking…",
  speaking: "Speaking",
};

export function VoiceCallButton({ active, onStart, onStop }: { active: boolean; onStart: () => void; onStop: () => void }) {
  return (
    <Button
      variant={active ? "destructive" : "ghost"}
      size="icon"
      className="h-8 w-8 shrink-0 rounded-full"
      onClick={active ? onStop : onStart}
      title={active ? "End voice call" : "Start voice call"}
      aria-label={active ? "End voice call" : "Start voice call"}
      data-testid="voice-call-button"
    >
      {active ? <PhoneOff className="h-4 w-4" /> : <Phone className="h-4 w-4" />}
    </Button>
  );
}

export function VoiceCallBar({ phase, muted, heard, onMute, onStop }: {
  phase: VoiceCallPhase;
  muted: boolean;
  heard: string;
  onMute: () => void;
  onStop: () => void;
}) {
  if (phase === "off") return null;
  return (
    <div
      className="flex items-center gap-2 rounded-md border border-accent/40 bg-accent/10 px-2 py-1 text-xs"
      role="status"
      data-testid="voice-call-bar"
    >
      <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-accent" aria-hidden />
      <span className="shrink-0 font-medium">{muted ? "Muted" : LABEL[phase]}</span>
      <span className="min-w-0 flex-1 truncate text-muted-foreground">{heard}</span>
      <Button variant="ghost" size="sm" className="h-6 px-2" onClick={onMute} aria-label={muted ? "Unmute" : "Mute"}>
        {muted ? <MicOff className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
      </Button>
      <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={onStop}>
        End call
      </Button>
    </div>
  );
}
