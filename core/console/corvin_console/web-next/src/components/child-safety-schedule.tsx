/** Weekly schedule editor, used for the tenant-wide schedule and for each child's own schedule. */
import * as React from "react";
import { useMutation } from "@tanstack/react-query";
import { Clock } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Notice, field, label, msg } from "@/components/child-safety-ui";
import * as cs from "@/lib/api/child-safety";
import { DAYS, MAX_WINDOWS, copyDay, scheduleProblem } from "@/lib/child-safety";
import { TEXT, type Lang } from "@/lib/child-safety-text";

export const EMPTY_SCHEDULE: cs.Schedule = { mon: [], tue: [], wed: [], thu: [], fri: [], sat: [], sun: [] };

export function ScheduleEditor(props: {
  lang: Lang; schedule: cs.Schedule; timezone: string;
  save: (schedule: cs.Schedule, timezone: string) => Promise<unknown>; onSaved: () => void; guard: (e: unknown) => void;
}) {
  const t = TEXT[props.lang];
  const [sched, setSched] = React.useState<cs.Schedule>(() => structuredClone(props.schedule));
  const [tz, setTz] = React.useState(props.timezone);
  const problem = scheduleProblem(sched, props.lang);
  const dirty = JSON.stringify(sched) !== JSON.stringify(props.schedule) || tz !== props.timezone;
  const save = useMutation({ mutationFn: () => props.save(sched, tz), onSuccess: props.onSaved, onError: props.guard });
  const none = DAYS.every((d) => sched[d].length === 0);
  const setWin = (d: cs.Day, i: number, k: 0 | 1, v: string) =>
    setSched((s) => ({ ...s, [d]: s[d].map((w, j) => (j === i ? (k === 0 ? [v, w[1]] : [w[0], v]) : w) as [string, string]) }));
  return (
    <div className="flex flex-col gap-3">
      <Notice kind="info">{none ? t.noTimes : t.outsideClosed}</Notice>
      {DAYS.map((d) => (
        <div key={d} className="flex flex-wrap items-center gap-2 border-b border-border/50 pb-2" data-testid={`day-${d}`}>
          <span className="w-24 text-sm font-medium">{t.days[d]}</span>
          <div className="flex flex-1 flex-wrap items-center gap-2">
            {sched[d].map(([a, b], i) => (
              <span key={i} className="flex items-center gap-1">
                <input type="time" className={field} value={a} aria-label={t.startN(t.days[d], i + 1)} onChange={(e) => setWin(d, i, 0, e.target.value)} />
                <span>-</span>
                <input type="time" className={field} value={b === "24:00" ? "23:59" : b} aria-label={t.endN(t.days[d], i + 1)} onChange={(e) => setWin(d, i, 1, e.target.value)} />
                <Button size="sm" variant="ghost" aria-label={t.removeWindow(i + 1, t.days[d])}
                  onClick={() => setSched((s) => ({ ...s, [d]: s[d].filter((_, j) => j !== i) }))}>x</Button>
              </span>
            ))}
            {sched[d].length === 0 && <span className="text-sm text-muted-foreground">{t.closedLower}</span>}
          </div>
          <Button size="sm" variant="outline" disabled={sched[d].length >= MAX_WINDOWS}
            onClick={() => setSched((s) => ({ ...s, [d]: [...s[d], ["15:00", "18:00"]] }))}>
            <Clock className="mr-1 h-3 w-3" />{t.add}
          </Button>
        </div>
      ))}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" onClick={() => setSched((s) => copyDay(s, "mon", ["tue", "wed", "thu", "fri"]))}>{t.copyMonday}</Button>
        <Button size="sm" variant="outline" onClick={() => setSched(structuredClone(EMPTY_SCHEDULE))}>{t.clearAll}</Button>
        <label className="ml-auto flex items-center gap-2 text-sm"><span className={label}>{t.timeZone}</span>
          <Input className="h-8 w-44" value={tz} onChange={(e) => setTz(e.target.value)} aria-label={t.timeZone} placeholder={t.tzPlaceholder} />
        </label>
      </div>
      {problem && <Notice kind="error">{problem}</Notice>}
      {save.isError && <Notice kind="error">{msg(save.error)}</Notice>}
      {save.isSuccess && !dirty && <Notice kind="ok">{t.saved}</Notice>}
      <Button disabled={!dirty || problem !== null || save.isPending} onClick={() => save.mutate()}>{t.saveSchedule}</Button>
    </div>
  );
}
