/**
 * A video in a chat message (an artifact part with a video mime).
 *
 * A source that cannot be played — the file is gone, the server answers an error, or it is
 * not a video the browser can decode — shows a sentence that says so instead of an empty
 * black player (the plain <video> it replaces had no error path at all). The download bar
 * of the artifact card stays, so the file can still be fetched when it exists.
 */
import * as React from "react";
import { AlertCircle } from "lucide-react";

/** The sentence for a MediaError code (HTMLMediaElement.error.code); exported for the unit test. */
export function videoErrorText(code: number | undefined): string {
  switch (code) {
    case 1: return "Loading the video was stopped.";
    case 2: return "The video could not be loaded: the source is not reachable.";
    case 3: return "The video could not be decoded: the file is damaged or not a video.";
    case 4: return "This video cannot be played: the source is missing or not a supported video.";
    default: return "This video cannot be played.";
  }
}

export function ChatVideo({ src, name }: { src: string; name: string }) {
  const [failed, setFailed] = React.useState<string | null>(null);
  if (failed) {
    return (
      <div className="flex items-center gap-2 bg-destructive/10 p-4 text-sm text-destructive" role="alert" data-testid="chat-video-error">
        <AlertCircle className="h-4 w-4 shrink-0" />
        <span>{failed} <span className="text-muted-foreground">({name})</span></span>
      </div>
    );
  }
  return (
    <video
      src={src}
      controls
      preload="metadata"
      className="max-h-[32rem] w-full bg-black object-contain"
      data-testid="chat-video"
      onError={(e) => setFailed(videoErrorText(e.currentTarget.error?.code))}
    >
      Your browser does not support inline video playback.
    </video>
  );
}
