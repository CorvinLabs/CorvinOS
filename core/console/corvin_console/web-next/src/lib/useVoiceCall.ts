import * as React from "react";

/** Voice call of one chat: streams the microphone to the local engine and plays what it answers. */
export type VoiceCallPhase = "off" | "connecting" | "listening" | "hearing" | "thinking" | "speaking";

interface ServerEvent {
  type: "ready" | "listening" | "transcript" | "delegate" | "audio" | "hangup" | "error";
  text?: string;
  wav?: string;
  speech?: boolean;
  barge_in?: boolean;
  message?: string;
}

interface Resources {
  ws: WebSocket;
  stream?: MediaStream;
  ctx?: AudioContext;
  audio: HTMLAudioElement;
  queue: string[];
  hangupAfterPlayback: boolean;
}

export function voiceCallUrl(sid: string): string {
  const scheme = window.location.protocol === "https:" ? "wss" : "ws";
  return `${scheme}://${window.location.host}/v1/console/chat/sessions/${encodeURIComponent(sid)}/voice-call`;
}

export function useVoiceCall(
  sid: string,
  { onDelegate, onError }: { onDelegate: (text: string) => void; onError: (message: string) => void },
) {
  const [phase, setPhase] = React.useState<VoiceCallPhase>("off");
  const [muted, setMuted] = React.useState(false);
  const [heard, setHeard] = React.useState("");
  const res = React.useRef<Resources | null>(null);
  const mutedRef = React.useRef(false);
  const callbacks = React.useRef({ onDelegate, onError });
  callbacks.current = { onDelegate, onError };

  const stop = React.useCallback(() => {
    const r = res.current;
    res.current = null;
    if (r) {
      r.audio.pause();
      r.stream?.getTracks().forEach((t) => t.stop());
      void r.ctx?.close().catch(() => {});
      r.ws.close();
    }
    mutedRef.current = false;
    setMuted(false);
    setHeard("");
    setPhase("off");
  }, []);

  const playNext = React.useCallback((r: Resources) => {
    const src = r.queue.shift();
    if (!src) {
      if (r.ws.readyState === WebSocket.OPEN) r.ws.send(JSON.stringify({ type: "playing", on: false }));
      if (r.hangupAfterPlayback) stop();
      else setPhase("listening");
      return;
    }
    r.audio.src = src;
    setPhase("speaking");
    r.ws.send(JSON.stringify({ type: "playing", on: true }));
    void r.audio.play().catch(() => playNext(r));
  }, [stop]);

  const start = React.useCallback(async () => {
    if (res.current) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      callbacks.current.onError("This browser gives no microphone access here (HTTPS or localhost required).");
      return;
    }
    setPhase("connecting");
    const ws = new WebSocket(voiceCallUrl(sid));
    ws.binaryType = "arraybuffer";
    const r: Resources = { ws, audio: new Audio(), queue: [], hangupAfterPlayback: false };
    res.current = r;
    r.audio.onended = () => playNext(r);

    const fail = (message: string) => {
      if (res.current !== r) return;
      callbacks.current.onError(message);
      stop();
    };
    ws.onerror = () => fail("The voice call could not connect.");
    ws.onclose = () => fail("The voice call ended unexpectedly.");
    ws.onmessage = (event: MessageEvent<string>) => {
      if (res.current !== r) return;
      const msg = JSON.parse(event.data) as ServerEvent;
      if (msg.type === "ready") setPhase("listening");
      else if (msg.type === "listening") {
        if (msg.barge_in) {
          r.queue.length = 0;
          r.audio.pause();
          ws.send(JSON.stringify({ type: "playing", on: false }));
        }
        setPhase(msg.speech ? "hearing" : "listening");
      } else if (msg.type === "transcript") {
        setHeard(msg.text ?? "");
        setPhase("thinking");
      } else if (msg.type === "delegate" && msg.text) callbacks.current.onDelegate(msg.text);
      else if (msg.type === "audio" && msg.wav) {
        r.queue.push(`data:audio/wav;base64,${msg.wav}`);
        if (r.audio.paused || r.audio.ended) playNext(r);
      } else if (msg.type === "hangup") r.hangupAfterPlayback = true;
      else if (msg.type === "error" && msg.message) {
        callbacks.current.onError(msg.message);
        setPhase("listening");
      }
    };

    try {
      r.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (res.current !== r) {
        r.stream.getTracks().forEach((t) => t.stop());
        return;
      }
      r.ctx = new AudioContext();
      await r.ctx.audioWorklet.addModule(`${import.meta.env.BASE_URL}voice-capture-worklet.js`);
      if (res.current !== r) return;
      const node = new AudioWorkletNode(r.ctx, "voice-capture");
      node.port.onmessage = (e: MessageEvent<ArrayBuffer>) => {
        if (!mutedRef.current && ws.readyState === WebSocket.OPEN) ws.send(e.data);
      };
      r.ctx.createMediaStreamSource(r.stream).connect(node);
    } catch (err) {
      fail(err instanceof DOMException && err.name === "NotAllowedError"
        ? "Microphone access was denied."
        : "The microphone could not be opened.");
    }
  }, [sid, stop, playNext]);

  const toggleMute = React.useCallback(() => {
    mutedRef.current = !mutedRef.current;
    setMuted(mutedRef.current);
  }, []);

  /** Speak a finished chat answer. False when no call is on. */
  const announce = React.useCallback((text: string): boolean => {
    const ws = res.current?.ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify({ type: "announce", text }));
    return true;
  }, []);

  const isActive = React.useCallback(() => res.current !== null, []);

  // Leaving the chat (or switching main <-> side) hangs up.
  React.useEffect(() => stop, [sid, stop]);

  return { phase, muted, heard, start, stop, toggleMute, announce, isActive };
}
