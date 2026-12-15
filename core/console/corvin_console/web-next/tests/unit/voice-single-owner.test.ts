// One owner per spoken voice summary (ADR-2349), client side: what the console SPA sends so the server can arbitrate.
// The end-to-end proof (two real clients, one play) is the IDE chat plugin's tests/e2e-voice-single-owner.test.mjs.
import { afterEach, describe, expect, it, vi } from "vitest";
import { ttsBlob } from "@/lib/api/memory";
import { claimVoice, recapClaimKey } from "@/lib/api/voice-claim";

afterEach(() => vi.unstubAllGlobals());

const bodyOf = (f: ReturnType<typeof vi.fn>, n = 0) => JSON.parse(String((f.mock.calls[n][1] as RequestInit).body));

describe("ttsBlob names the turn it speaks", () => {
  it("sends turn_id and origin with the session, nothing without a claim", async () => {
    const f = vi.fn(async () => new Response("audio", { status: 200 }));
    vi.stubGlobal("fetch", f);
    await ttsBlob("hi", "de", "c", "sid1", undefined, undefined, undefined, { turnId: "t-1", origin: false });
    expect(bodyOf(f)).toMatchObject({ sid: "sid1", turn_id: "t-1", origin: false });
    await ttsBlob("hi", "de", "c", "sid1");
    expect(bodyOf(f, 1)).not.toHaveProperty("turn_id");
    expect(bodyOf(f, 1)).not.toHaveProperty("origin");
  });

  it("a refused client (204) gets an empty blob: it stays silent and shows no error", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204, headers: { "X-Corvin-Voice-Owner": "other" } })));
    const blob = await ttsBlob("hi", "de", "c", "sid1", undefined, undefined, undefined, { turnId: "t-1", origin: true });
    expect(blob.size).toBe(0);
  });
});

describe("claimVoice (a task recap)", () => {
  it("posts the key and reports the verdict", async () => {
    const f = vi.fn(async () => new Response(JSON.stringify({ granted: false }), { status: 200, headers: { "content-type": "application/json" } }));
    vi.stubGlobal("fetch", f);
    expect(await claimVoice("sid1", recapClaimKey("T-9"), "c")).toBe(false);
    expect(String(f.mock.calls[0][0])).toContain("/voice/claim");
    expect(bodyOf(f)).toEqual({ sid: "sid1", key: "recap:T-9" });
  });

  it("fails open: a console that cannot answer must not make the recap silent", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("offline"); }));
    expect(await claimVoice("sid1", "recap:T-9", "c")).toBe(true);
  });
});
