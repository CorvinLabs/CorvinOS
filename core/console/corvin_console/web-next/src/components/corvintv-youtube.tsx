/**
 * CorvinTV on YouTube: the channel's videos grouped by playlist. This is only the list - the page plays
 * the picked video on its one stage (`youTubeEmbed`). Open by default, so everyone sees how many videos the
 * channel has; the operator can collapse it to keep their own videos in view. The intro video plays once per tenant after the plugin is installed.
 */
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, Play, Youtube } from "lucide-react";
import { api } from "@/lib/api/client";

/** The YouTube video on the page's stage. */
export interface YouTubePick { id: string; title: string }
interface YtVideo { id: string; title: string; published: string }
interface YtGroup { id: string; title: string; videos: YtVideo[] }
interface YtChannel { channel_id: string; intro_id: string; playlists: YtGroup[]; intro_pending: boolean; error?: string }

const BASE = "/video";
const thumb = (id: string) => `https://i.ytimg.com/vi/${id}/mqdefault.jpg`;
export const youTubeEmbed = (id: string) => `https://www.youtube-nocookie.com/embed/${encodeURIComponent(id)}?rel=0&autoplay=1`;

export function YouTubeChannel({ csrf, playing, onPlay }: { csrf: string; playing: string | null; onPlay: (video: YouTubePick) => void }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["video", "youtube"], queryFn: ({ signal }) => api<YtChannel>(`${BASE}/youtube/channel`, { signal }), retry: false, staleTime: 300_000 });
  const seen = useMutation({
    mutationFn: () => api(`${BASE}/youtube/intro-seen`, { method: "POST", csrf }),
    onSuccess: () => qc.setQueryData<YtChannel>(["video", "youtube"], (o) => (o ? { ...o, intro_pending: false } : o)),
  });
  const [open, setOpen] = useState(true);
  const introShown = useRef(false);

  // The intro plays exactly once: opened here, marked as seen on the server straight away.
  useEffect(() => {
    if (q.data?.intro_pending && !introShown.current && csrf) {
      introShown.current = true;
      const id = q.data.intro_id;
      const intro = q.data.playlists.flatMap((g) => g.videos).find((v) => v.id === id);
      onPlay({ id, title: intro?.title ?? "Welcome to CorvinTV" });
      seen.mutate();
    }
  }, [q.data, csrf]); // eslint-disable-line react-hooks/exhaustive-deps

  const data = q.data;
  if (q.isError || !data) return null;
  const total = data.playlists.reduce((n, g) => n + g.videos.length, 0);

  return (
    <section className="px-6 pt-4" data-testid="youtube-channel">
      <h2 className="text-sm font-semibold mb-2">
        <button type="button" onClick={() => setOpen((o) => !o)} aria-expanded={open} data-testid="youtube-toggle"
          className="w-full text-left flex items-center gap-2 py-1">
          {open ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
          <Youtube className="w-4 h-4" /> CorvinTV on YouTube
          <span className="text-xs font-normal text-muted-foreground">· {total} {total === 1 ? "video" : "videos"}</span>
        </button>
      </h2>
      {open && (
        <>
          {data.playlists.length === 0 && <p className="text-sm text-muted-foreground">{data.error === "unavailable_by_policy"
            ? "This workspace's network policy does not allow YouTube." : "The channel's videos could not be loaded right now."}</p>}
          {data.playlists.map((g) => (
            <div key={g.id || g.title} className="mb-4" data-testid={`yt-playlist-${g.id || "more"}`}>
              <h3 className="text-xs font-semibold text-muted-foreground mb-2">{g.title} <span className="font-normal">· {g.videos.length}</span></h3>
              <ul className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-5 gap-3">
                {g.videos.map((v) => (
                  <li key={v.id}>
                    <button type="button" onClick={() => onPlay({ id: v.id, title: v.title })} aria-current={playing === v.id}
                      className={`w-full text-left rounded-lg border p-2 transition ${playing === v.id ? "border-accent bg-accent/10" : "border-border hover:bg-muted/40"}`}>
                      <div className="relative aspect-video rounded-md overflow-hidden border border-border bg-muted/40">
                        <img src={thumb(v.id)} alt="" className="w-full h-full object-cover" loading="lazy" />
                        <Play className="absolute inset-0 m-auto w-8 h-8 text-white drop-shadow" />
                      </div>
                      <div className="text-xs font-medium mt-2 line-clamp-2">{v.title}</div>
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </>
      )}
    </section>
  );
}
