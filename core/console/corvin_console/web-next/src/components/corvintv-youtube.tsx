/**
 * CorvinTV on YouTube: the channel's videos grouped by playlist, played in the browser through the
 * YouTube embed. The intro video opens once per tenant after the plugin is installed.
 */
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Play, Youtube, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api/client";

interface YtVideo { id: string; title: string; published: string }
interface YtGroup { id: string; title: string; videos: YtVideo[] }
interface YtChannel { channel_id: string; intro_id: string; playlists: YtGroup[]; intro_pending: boolean; error?: string }

const BASE = "/video";
const thumb = (id: string) => `https://i.ytimg.com/vi/${id}/mqdefault.jpg`;
const embed = (id: string, autoplay: boolean) =>
  `https://www.youtube-nocookie.com/embed/${encodeURIComponent(id)}?rel=0${autoplay ? "&autoplay=1" : ""}`;

export function YouTubeChannel({ csrf }: { csrf: string }) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["video", "youtube"], queryFn: ({ signal }) => api<YtChannel>(`${BASE}/youtube/channel`, { signal }), retry: false, staleTime: 300_000 });
  const seen = useMutation({
    mutationFn: () => api(`${BASE}/youtube/intro-seen`, { method: "POST", csrf }),
    onSuccess: () => qc.setQueryData<YtChannel>(["video", "youtube"], (o) => (o ? { ...o, intro_pending: false } : o)),
  });
  const [playing, setPlaying] = useState<string | null>(null);
  const introShown = useRef(false);

  // The intro plays exactly once: opened here, marked as seen on the server straight away.
  useEffect(() => {
    if (q.data?.intro_pending && !introShown.current && csrf) {
      introShown.current = true;
      setPlaying(q.data.intro_id);
      seen.mutate();
    }
  }, [q.data, csrf]); // eslint-disable-line react-hooks/exhaustive-deps

  const data = q.data;
  if (q.isError || !data) return null;

  return (
    <section className="px-6 pt-4" data-testid="youtube-channel">
      <h2 className="text-sm font-semibold flex items-center gap-2 mb-2"><Youtube className="w-4 h-4" /> CorvinTV on YouTube</h2>
      {playing && (
        <div className="relative max-w-3xl my-[3px] mb-4" data-testid="youtube-player">
          <div className="aspect-video rounded-lg overflow-hidden border border-border bg-black">
            <iframe key={playing} className="w-full h-full" src={embed(playing, true)} title="CorvinTV video"
              allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowFullScreen referrerPolicy="strict-origin-when-cross-origin" />
          </div>
          <Button variant="ghost" size="sm" className="absolute top-2 right-2 h-7 px-2 bg-black/60 text-white hover:bg-black/80" aria-label="Close player" onClick={() => setPlaying(null)}><X className="w-3 h-3" /></Button>
        </div>
      )}
      {data.playlists.length === 0 && <p className="text-sm text-muted-foreground">The channel's videos could not be loaded right now.</p>}
      {data.playlists.map((g) => (
        <div key={g.id || g.title} className="mb-4" data-testid={`yt-playlist-${g.id || "more"}`}>
          <h3 className="text-xs font-semibold text-muted-foreground mb-2">{g.title} <span className="font-normal">· {g.videos.length}</span></h3>
          <ul className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-5 gap-3">
            {g.videos.map((v) => (
              <li key={v.id}>
                <button type="button" onClick={() => setPlaying(v.id)} aria-current={playing === v.id}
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
    </section>
  );
}
