/** Automatic posting to YouTube: where each post stands, the confirm dialog, and the Settings card. */
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { api, media } from "../api";
import { fmtDuration } from "../format";
import { usePoll } from "../hooks";
import type { Clip, PostingStatus, PreparedClip, PublishJob, PublishMode, Settings, Visibility, YouTubeSpec } from "../types";
import { CopyButton } from "./campaign";
import { Icon } from "./Icon";
import { Alert, Bar, Modal, Spinner, attempt, plural, useDialogs, useToast } from "./ui";

export const LIVE: PublishJob["state"][] = ["waiting", "uploading", "check", "uploaded", "scheduled"];
export const isLive = (j?: PublishJob | null) => !!j && LIVE.includes(j.state);

/** "Today 6:00 PM", "Tomorrow 9:30 AM", "Tue, Dec 8, 6:00 PM" */
export function fmtWhen(ts: number): string {
  const d = new Date(ts * 1000);
  const at = d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  const midnight = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((midnight(d) - midnight(new Date())) / 86400000);
  if (days === 0) return `Today ${at}`;
  if (days === 1) return `Tomorrow ${at}`;
  if (days === -1) return `Yesterday ${at}`;
  return `${d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })}, ${at}`;
}

const pad = (n: number) => String(n).padStart(2, "0");
/** value for <input type="datetime-local"> in this Mac's time */
const toLocalInput = (ts: number) => {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const fromLocalInput = (v: string): number | null => {
  const t = v ? new Date(v).getTime() : NaN;
  return Number.isFinite(t) ? t / 1000 : null;
};
/** the next full hour at least half an hour away */
const nextHour = () => Math.ceil((Date.now() / 1000 + 1800) / 3600) * 3600;
const bytes = (s: string) => new TextEncoder().encode(s).length;

export function usePostingStatus(interval: number | null = null) {
  return usePoll(api.postingStatus, [], interval);
}

/** A campaign's or a clip's posts, refreshed quickly while something is uploading. ``onSettled`` runs when a post changes state. */
export function usePublishJobs(q: { campaign_id?: string; clip_id?: string }, onSettled?: () => void) {
  const [fast, setFast] = useState(false);
  const p = usePoll(() => api.publishJobs(q), [q.campaign_id, q.clip_id], fast ? 1500 : 8000);
  const jobs = useMemo(() => p.data?.jobs ?? [], [p.data]);
  useEffect(() => setFast(jobs.some((j) => j.state === "uploading" || (j.state === "waiting" && !p.data?.paused && j.channel_status === "connected"))), [jobs, p.data?.paused]);
  const sig = p.data ? jobs.map((j) => `${j.id}:${j.state}`).join() : null;
  const last = useRef<string | null>(null);
  const settled = useRef(onSettled);
  settled.current = onSettled;
  useEffect(() => {
    if (sig !== null && last.current !== null && sig !== last.current) settled.current?.();
    if (sig !== null) last.current = sig;
  }, [sig]);
  useEffect(() => {
    last.current = null;
  }, [q.campaign_id, q.clip_id]);
  const byClip = useMemo(() => new Map(jobs.map((j) => [j.clip_id, j])), [jobs]);
  return { jobs, byClip, paused: p.data?.paused ?? null, retryAt: p.data?.retry_at ?? null, retryWhy: p.data?.retry_why ?? null, refresh: p.refresh, loaded: !!p.data };
}

/** Rejecting a clip must stop these: they would still go public. */
const GOES_PUBLIC: PublishJob["state"][] = ["waiting", "uploading", "scheduled"];
/** A video YouTube already has (or is receiving): changing the clip doesn't change it. */
const SENT: PublishJob["state"][] = ["uploading", "check", "uploaded", "scheduled"];
export const isOnYouTube = (c: Clip) => !!c.publish && SENT.includes(c.publish.state) && !c.posted?.shorts;

/** Before clips are rejected: if any is on its way to YouTube, offer to cancel those posts. False = don't reject. */
export function useRejectGuard() {
  const toast = useToast();
  const { confirm } = useDialogs();
  return async (clips: Clip[]): Promise<boolean> => {
    const going = clips.filter((c) => c.status !== "rejected" && c.publish && GOES_PUBLIC.includes(c.publish.state) && !c.posted?.shorts);
    if (!going.length) return true;
    const one = going.length === 1;
    const ok = await confirm({
      title: one ? "This clip is on its way to YouTube" : `${going.length} of these clips are on their way to YouTube`,
      body: `Rejecting a clip doesn't stop its post by itself. Cancel ${one ? "the post" : "those posts"} too? A video already on YouTube stays there as private.`,
      confirm: `Cancel ${one ? "the post" : "the posts"} and reject`,
      cancel: "Keep as is",
      danger: true,
    });
    if (!ok) return false;
    return attempt(toast, async () => {
      for (const c of going) {
        const job = (await api.publishJobs({ clip_id: c.id })).jobs.find((j) => GOES_PUBLIC.includes(j.state));
        if (job) await api.cancelPost(job.id);
      }
    });
  };
}

/** For dialogs that change many clips at once. */
export function OnYouTubeNote({ clips }: { clips: Clip[] }) {
  const n = clips.filter(isOnYouTube).length;
  if (!n) return null;
  return (
    <Alert kind="warn">
      {n === 1 ? "One of these clips is" : `${n} of these clips are`} already on YouTube (scheduled or private). Changes here don't change {n === 1 ? "that video" : "those videos"}: it goes out as it was uploaded.
    </Alert>
  );
}

/** Small badge for clip cards. */
export function PublishBadge({ publish }: { publish?: Clip["publish"] }) {
  if (!publish) return null;
  if (publish.state === "scheduled" && publish.publish_at)
    return (
      <span className="badge info" title="Goes public on YouTube at this time">
        <Icon name="clock" size={11} /> {fmtWhen(publish.publish_at)}
      </span>
    );
  if (publish.state === "waiting" || publish.state === "uploading")
    return (
      <span className="badge accent">
        {publish.state === "uploading" ? <Spinner size={11} /> : <Icon name="upload" size={11} />} YouTube
      </span>
    );
  if (publish.state === "check" || publish.state === "failed")
    return (
      <span className="badge warn" title={publish.error ?? undefined}>
        <Icon name="alert" size={11} /> YouTube post
      </span>
    );
  if (publish.state === "uploaded")
    return (
      <span className="badge" title={publish.error ?? "On YouTube, not public"}>
        <Icon name="upload" size={11} /> on YouTube, not public
      </span>
    );
  return null;
}

// -------------------------------------------------------------------------------- one post
export function JobStatus({ job, paused, onChange }: { job: PublishJob; paused: string | null; onChange: () => Promise<void> | void }) {
  const toast = useToast();
  const { confirm, prompt } = useDialogs();
  const [busy, setBusy] = useState(false);
  const [timing, setTiming] = useState<"move" | "retry" | null>(null);
  const run = (fn: () => Promise<unknown>, done?: string) =>
    attempt(toast, async () => {
      setBusy(true);
      try {
        await fn();
        if (done) toast(done);
      } finally {
        await onChange(); // even after an error: the server may know better where it stands
        setBusy(false);
      }
    });
  const expired = job.channel_status !== "connected" && (isLive(job) || job.can_retry);
  const gone = job.channel_status === "disconnected";
  // nothing can be changed or checked on a disconnected channel, so those can be taken off the list too
  const removable = job.state === "failed" || job.state === "uploaded" || (gone && (job.state === "scheduled" || job.state === "check" || job.state === "waiting"));
  const timePassed = job.publish_at != null && job.publish_at < Date.now() / 1000 + 300;
  const note = job.error && (job.state === "failed" || job.state === "check" || job.state === "uploaded" || job.code);
  const makePublic = async () => {
    if (await confirm({ title: "Make it public now?", body: `“${job.title}” becomes visible to everyone on ${job.channel_name}.`, confirm: "Make public" })) run(() => api.makePublic(job.id), "It's public on YouTube");
  };
  return (
    <div className="pub-job">
      <div className="row wrap" style={{ gap: 8 }}>
        {job.state === "waiting" && (
          <span className={`badge ${paused || expired ? "warn" : "accent"}`}>
            <Icon name="clock" size={11} /> {expired ? "Waiting for the login" : paused ? "Paused" : job.code === "network" ? "Waiting for the connection" : "Waiting to upload"}
          </span>
        )}
        {job.state === "uploading" && (
          <span className="badge accent">
            <Spinner size={11} /> Uploading {Math.round(job.progress * 100)}%
          </span>
        )}
        {job.state === "scheduled" && job.publish_at && (
          <span className={`badge ${job.code ? "warn" : "info"}`} title="On YouTube now, private until this time">
            <Icon name="clock" size={11} /> Scheduled · {fmtWhen(job.publish_at)}
          </span>
        )}
        {job.state === "uploaded" && <span className={`badge ${job.code ? "warn" : ""}`}>On YouTube · {job.visibility === "unlisted" ? "unlisted" : "private"}</span>}
        {job.state === "check" && (
          <span className="badge warn">
            <Icon name="alert" size={11} /> Check your channel
          </span>
        )}
        {job.state === "failed" && (
          <span className="badge danger">
            <Icon name="x" size={11} /> {job.video_id ? "Problem on YouTube" : "Not posted"}
          </span>
        )}
        {job.state === "posted" && job.code === "removed" && (
          <span className="badge danger">
            <Icon name="alert" size={11} /> Removed by YouTube
          </span>
        )}
        {(job.state === "waiting" || job.state === "uploading") && job.publish_at && <span className="tiny muted">goes public {fmtWhen(job.publish_at)}</span>}
        {job.state !== "posted" && <span className="tiny muted">{job.channel_name}</span>}
      </div>
      {job.state === "uploading" && <Bar value={job.progress} />}
      {note && <span className={`small ${job.state === "failed" || job.state === "posted" ? "danger-text" : "warn-text"}`}>{job.error}</span>}
      {expired && (
        <span className="small">
          {gone ? (
            <>
              {job.channel_name} is disconnected. <Link to="/settings?view=basic#posting">Connect it again</Link> to change this post, or press Stop following.
            </>
          ) : (
            <>
              <Link to="/settings?view=basic#posting">Reconnect {job.channel_name}</Link> to {job.state === "waiting" ? "continue" : "change this post"}.
            </>
          )}
        </span>
      )}
      <div className="row wrap" style={{ gap: 6 }}>
        {job.state === "check" && job.can_check && (
          <button className="btn sm primary" disabled={busy || expired} onClick={() => run(() => api.retryPost(job.id, null))}>
            <Icon name="refresh" /> Check again
          </button>
        )}
        {job.state === "check" && (
          <>
            <button
              className="btn sm"
              disabled={busy || expired}
              onClick={async () => {
                const url = await prompt({ title: "It's on YouTube", label: "Link to the video", placeholder: "https://www.youtube.com/shorts/…", confirm: "Save" });
                if (url) run(() => api.resolvePost(job.id, url));
              }}
            >
              It's there
            </button>
            <button
              className="btn sm"
              disabled={busy}
              onClick={async () => {
                if (await confirm({ title: "It isn't on your channel?", body: "Look in YouTube Studio → Content first (private videos show there too). If it is there and you upload it again, you'll have it twice.", confirm: "It isn't there" })) run(() => api.resolvePost(job.id, null));
              }}
            >
              It isn't
            </button>
          </>
        )}
        {job.can_retry &&
          (job.code === "missed" || timePassed ? (
            <>
              <button className="btn sm" disabled={busy || expired} onClick={() => setTiming("retry")}>
                <Icon name="clock" /> New time
              </button>
              <button
                className="btn sm"
                disabled={busy || expired}
                onClick={async () => {
                  if (await confirm({ title: "Post it now?", body: `“${job.title}” goes public on ${job.channel_name} as soon as it is uploaded.`, confirm: "Post now" })) run(() => api.retryPost(job.id, null));
                }}
              >
                Post now
              </button>
            </>
          ) : (
            <button className="btn sm" disabled={busy || expired} onClick={() => run(() => api.retryPost(job.id, job.publish_at))}>
              <Icon name="refresh" /> Retry
            </button>
          ))}
        {job.state === "uploaded" && (
          <button className="btn sm primary" disabled={busy || expired} onClick={makePublic}>
            {busy ? <Spinner /> : <Icon name="eye" />} Make public
          </button>
        )}
        {job.state === "scheduled" && (
          <button className="btn sm" disabled={busy || expired} onClick={makePublic}>
            Post now
          </button>
        )}
        {(job.state === "uploaded" || job.state === "scheduled" || (job.state === "waiting" && job.publish_at)) && (
          <button className="btn sm" disabled={busy || expired} onClick={() => setTiming("move")}>
            <Icon name="clock" /> {job.state === "uploaded" ? "Schedule" : "Change time"}
          </button>
        )}
        {(job.state === "waiting" || job.state === "uploading") && (
          <button className="btn sm ghost" disabled={busy} onClick={() => run(() => api.cancelPost(job.id))}>
            Cancel
          </button>
        )}
        {job.state === "scheduled" && (
          <button
            className="btn sm ghost"
            disabled={busy || expired}
            onClick={async () => {
              if (await confirm({ title: "Cancel the schedule?", body: "The video stays on YouTube as private. You can make it public or schedule it again.", confirm: "Cancel the schedule", cancel: "Keep it" })) run(() => api.cancelPost(job.id), "Schedule cancelled: it stays private");
            }}
          >
            Cancel schedule
          </button>
        )}
        {job.studio_url && job.state !== "posted" && (
          <a className="btn sm ghost" href={job.studio_url} target="_blank" rel="noreferrer">
            <Icon name="link" /> Open in Studio
          </a>
        )}
        {removable && (
          <button
            className="btn sm ghost"
            disabled={busy}
            title={job.video_id || gone ? "ClipStudio stops following it. Anything on YouTube stays as it is." : "Clear this message"}
            onClick={async () => {
              const body =
                job.state === "scheduled"
                  ? "It is still scheduled on YouTube and will go public at its time. ClipStudio stops following it, and the clip can be posted again."
                  : "Anything already on YouTube stays as it is. ClipStudio no longer checks it, and the clip can be posted again.";
              if ((!job.video_id && !gone) || (await confirm({ title: "Stop following this post?", body, confirm: "Stop following" }))) run(() => api.dismissPost(job.id));
            }}
          >
            {job.video_id || gone ? "Stop following" : "Dismiss"}
          </button>
        )}
      </div>
      {timing && (
        <TimeDialog
          initial={job.publish_at}
          onClose={() => setTiming(null)}
          onPick={(t) => {
            setTiming(null);
            run(() => (timing === "move" ? api.reschedulePost(job.id, t) : api.retryPost(job.id, t)), `Set for ${fmtWhen(t)}`);
          }}
        />
      )}
    </div>
  );
}

function TimeDialog({ initial, onClose, onPick }: { initial: number | null; onClose: () => void; onPick: (t: number) => void }) {
  const [v, setV] = useState(toLocalInput(initial && initial > Date.now() / 1000 + 600 ? initial : nextHour()));
  const t = fromLocalInput(v);
  const soon = t != null && t < Date.now() / 1000 + 300;
  return (
    <Modal
      title="When should it go public?"
      onClose={onClose}
      actions={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary" disabled={t == null || soon} onClick={() => t != null && onPick(t)}>
            Set time
          </button>
        </>
      }
    >
      <div className="field">
        <label htmlFor="pub-when">Date and time (this Mac's time)</label>
        <input id="pub-when" className="input" type="datetime-local" value={v} min={toLocalInput(Date.now() / 1000 + 360)} onChange={(e) => setV(e.target.value)} />
        {soon ? <span className="small danger-text">Pick a time at least 5 minutes from now.</span> : <span className="hint">Private until then, then public to everyone.</span>}
      </div>
    </Modal>
  );
}

/** Paused / login / progress line above the queue. */
export function PublishBar({ jobs, paused, retryAt, retryWhy, onChange }: { jobs: PublishJob[]; paused: string | null; retryAt?: number | null; retryWhy?: string | null; onChange: () => Promise<void> | void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const n = (s: PublishJob["state"]) => jobs.filter((j) => j.state === s).length;
  const [waiting, uploading] = [n("waiting"), n("uploading")];
  if (!paused && !waiting && !uploading) return null;
  const offline = !paused && !uploading && !!retryAt;
  const flip = () =>
    attempt(toast, async () => {
      setBusy(true);
      try {
        await (paused || offline ? api.resumePosting() : api.pausePosting());
        await onChange();
      } finally {
        setBusy(false);
      }
    });
  return (
    <div className={`pub-bar ${paused || offline ? "paused" : ""}`} role="status">
      <span className="small">
        {paused ? (
          <>
            <b>Posting is paused.</b> {paused}
          </>
        ) : offline ? (
          <>
            <b>{retryWhy ?? "Couldn't reach YouTube."}</b> Trying again at {new Date(retryAt! * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })} · {waiting} waiting
          </>
        ) : (
          <>
            {uploading > 0 && <Spinner size={13} />} <b>{uploading ? `Uploading ${plural(uploading, "clip")}` : "Getting ready to upload"}</b>
            {waiting > 0 && ` · ${waiting} waiting`}
            <span className="muted"> · keep ClipStudio open until the uploads finish</span>
          </>
        )}
      </span>
      <button className="btn sm" disabled={busy} onClick={flip} title={paused || offline ? undefined : "Uploads already running finish; nothing new starts"}>
        {busy ? <Spinner /> : null} {paused ? "Resume" : offline ? "Try now" : "Pause"}
      </button>
    </div>
  );
}

// -------------------------------------------------------------------------------- confirm dialog
const GAPS: [number, string][] = [
  [30, "30 minutes"],
  [60, "1 hour"],
  [120, "2 hours"],
  [180, "3 hours"],
  [360, "6 hours"],
  [720, "12 hours"],
  [1440, "1 day"],
];
const HOURS = Array.from({ length: 25 }, (_, h) => h);
const hourLabel = (h: number) => (h === 24 ? "midnight" : new Date(2000, 0, 1, h).toLocaleTimeString(undefined, { hour: "numeric" }));

function YesNo({ label, hint, value, onChange }: { label: string; hint: string; value: boolean | null; onChange: (v: boolean) => void }) {
  return (
    <div className={`pub-decl ${value == null ? "open" : ""}`}>
      <span className="stack" style={{ gap: 2 }}>
        <b className="small">{label}</b>
        <span className="tiny muted">{hint}</span>
      </span>
      <div className="seg" role="radiogroup" aria-label={label}>
        {([true, false] as const).map((v) => (
          <button key={String(v)} type="button" role="radio" aria-checked={value === v} className={value === v ? "active" : ""} onClick={() => onChange(v)}>
            {v ? "Yes" : "No"}
          </button>
        ))}
      </div>
    </div>
  );
}

/** What YouTube asks about every video; shared by the dialog and the campaign's defaults. */
export function Declarations({ v, onChange, disclosure }: { v: Pick<YouTubeSpec, "made_for_kids" | "paid_promotion" | "synthetic">; onChange: (p: Partial<YouTubeSpec>) => void; disclosure: boolean }) {
  return (
    <div className="stack sm">
      <YesNo label="Paid promotion" hint={disclosure ? "This campaign has a paid-post label, so this is usually Yes." : "A brand pays you for this video."} value={v.paid_promotion} onChange={(x) => onChange({ paid_promotion: x })} />
      <YesNo label="Made for kids" hint="Aimed at children. Turns off comments and some features." value={v.made_for_kids} onChange={(x) => onChange({ made_for_kids: x })} />
      <YesNo label="Altered or AI-made content" hint="Realistic people, places or events that were altered or made with AI. Captions and cuts don't count." value={v.synthetic} onChange={(x) => onChange({ synthetic: x })} />
    </div>
  );
}

type Row = { clip: PreparedClip; title: string; description: string };
const textProblem = (r: Row): string | null =>
  !r.title.trim()
    ? "Write a title"
    : r.title.trim().length > 100
      ? `Title is ${r.title.trim().length} of 100 characters`
      : /[<>]/.test(r.title) || /[<>]/.test(r.description)
        ? "YouTube doesn't allow < or >"
        : bytes(r.description.trim()) > 5000
          ? "Description is too long for YouTube"
          : null;

export function PublishDialog({ clipIds, status, onClose, onDone }: { clipIds: string[]; status: PostingStatus; onClose: () => void; onDone: () => Promise<void> | void }) {
  const toast = useToast();
  const prep = usePoll(() => api.preparePosts(clipIds), [clipIds.join()]);
  const [rows, setRows] = useState<Row[] | null>(null);
  const channels = status.channels.filter((c) => c.status === "connected");
  const [channel, setChannel] = useState(channels[0]?.id ?? "");
  const [visibility, setVisibility] = useState<Visibility>("private");
  const [category, setCategory] = useState("20");
  const [decl, setDecl] = useState<Pick<YouTubeSpec, "made_for_kids" | "paid_promotion" | "synthetic">>({ made_for_kids: null, paid_promotion: null, synthetic: null });
  const [mode, setMode] = useState<PublishMode>(clipIds.length > 1 ? "spaced" : "all");
  const [startNow, setStartNow] = useState(true);
  const [startAt, setStartAt] = useState(toLocalInput(nextHour()));
  const [gap, setGap] = useState(120);
  const [hoursOn, setHoursOn] = useState(true);
  const [hours, setHours] = useState<[number, number]>([9, 22]);
  const [cap, setCap] = useState(Math.min(3, status.daily_cap));
  const [order, setOrder] = useState<"list" | "score">("list");
  const [times, setTimes] = useState<(number | null)[] | null>(null);
  const [planErr, setPlanErr] = useState<string | null>(null);
  const [planTick, setPlanTick] = useState(0);
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // load once; the campaign's defaults fill the dialog
  useEffect(() => {
    if (!prep.data || rows) return;
    const ok = prep.data.clips.filter((c) => c.ok);
    setRows(ok.map((c) => ({ clip: c, title: c.title, description: c.description })));
    if (ok.length < 2) setMode("all");
    const d = ok.map((c) => c.defaults).find(Boolean);
    const same = ok.every((c) => JSON.stringify(c.defaults) === JSON.stringify(d ?? null)); // clips of one campaign
    if (d && same) {
      setVisibility(d.visibility);
      setCategory(d.category);
      setDecl({ made_for_kids: d.made_for_kids, paid_promotion: d.paid_promotion, synthetic: d.synthetic });
      if (channels.some((c) => c.id === d.channel_id)) setChannel(d.channel_id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prep.data, rows]);

  const n = rows?.length ?? 0;
  const single = n === 1;
  const scheduling = mode === "spaced";
  const start = startNow && !single ? null : fromLocalInput(startAt);
  const badStart = scheduling && !(startNow && !single) && (start == null || start < Date.now() / 1000 + 300);

  // the exact time of every clip, from the server (it knows the channel's other posts)
  useEffect(() => {
    setTimes(null);
    setPlanErr(null);
    if (!scheduling || !channel || !n || badStart) return;
    if (single) {
      setTimes([start]);
      return;
    }
    let live = true;
    const t = setTimeout(() => {
      api
        .planPosts({ channel_id: channel, count: n, start, gap_minutes: gap, from_hour: hoursOn ? hours[0] : null, to_hour: hoursOn ? hours[1] : null, daily_cap: cap })
        .then((r) => live && setTimes(r.times))
        .catch((e) => live && setPlanErr((e as Error).message));
    }, 250);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [scheduling, single, channel, n, start, badStart, gap, hoursOn, hours, cap, planTick]);

  const shown = useMemo(() => (order === "score" && rows ? [...rows].sort((a, b) => b.clip.score - a.clip.score) : rows ?? []), [rows, order]);
  const set = (id: string, p: Partial<Row>) => setRows((rs) => rs?.map((r) => (r.clip.clip_id === id ? { ...r, ...p } : r)) ?? null);
  const leaveOut = (id: string) => {
    // down to one clip: its two choices are "Now" and "At a time"
    if (n === 2) setMode((m) => (m === "sequence" || (m === "spaced" && startNow) ? "all" : m));
    setRows((x) => x?.filter((y) => y.clip.clip_id !== id) ?? null);
  };
  const move = (i: number, by: number) => {
    const next = [...shown];
    const j = i + by;
    if (j < 0 || j >= next.length) return;
    [next[i], next[j]] = [next[j], next[i]];
    setOrder("list");
    setRows(next);
  };
  const blocked = prep.data?.clips.filter((c) => !c.ok) ?? [];
  const manual = [...new Set(rows?.flatMap((r) => r.clip.manual) ?? [])];
  const campaign = rows?.[0]?.clip.campaign;
  const finalVis: Visibility = scheduling ? "public" : visibility;
  const missing = (["paid_promotion", "made_for_kids", "synthetic"] as const).some((k) => decl[k] == null);
  const badText = shown.some((r) => textProblem(r));
  const ready = n > 0 && !!channel && !missing && !badText && (!manual.length || checked) && (!scheduling || (!!times && times.length === n && !badStart));
  const why = !n ? "" : missing ? "Answer YouTube's three questions." : badText ? "Fix the marked titles or descriptions." : manual.length && !checked ? "Tick the manual steps." : badStart ? "Pick a time at least 5 minutes from now." : scheduling && !times ? planErr ?? "Working out the times…" : "";

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const r = await api.publish({
        channel_id: channel,
        mode,
        visibility: finalVis,
        made_for_kids: decl.made_for_kids!,
        paid_promotion: decl.paid_promotion!,
        synthetic: decl.synthetic!,
        category,
        items: shown.map((x, i) => ({ clip_id: x.clip.clip_id, title: x.title.trim(), description: x.description.trim(), publish_at: scheduling ? times![i] : null })),
      });
      toast(`${plural(r.jobs.length, "clip")} ${scheduling ? "scheduled: uploading now" : "on the way to YouTube"}`);
      await onDone();
      onClose();
    } catch (e) {
      setError((e as Error).message);
      setPlanTick((x) => x + 1); // the times may have moved while the dialog was open
      setBusy(false);
    }
  };
  const ch = channels.find((c) => c.id === channel);

  return (
    <Modal
      title={n > 1 ? `Post ${n} clips to YouTube` : "Post to YouTube"}
      wide
      dirty
      onClose={onClose}
      actions={
        <div className="pub-foot">
          <span className="small muted">{why || (ch && n ? `${plural(n, "clip")} → ${ch.name} · ${scheduling ? "private until its time, then public" : finalVis}` : "")}</span>
          <span className="row">
            <button className="btn" onClick={onClose} disabled={busy}>
              Cancel
            </button>
            <button className="btn primary" disabled={!ready || busy} onClick={submit}>
              {busy ? <Spinner /> : <Icon name="upload" />} {scheduling ? "Schedule" : "Post"}
              {n > 1 ? ` ${n} clips` : ""}
            </button>
          </span>
        </div>
      }
    >
      {error && <Alert kind="danger">{error}</Alert>}
      {prep.error && !prep.data && <Alert kind="danger">{prep.error}</Alert>}
      {!rows && !prep.error && (
        <div className="row small muted">
          <Spinner /> Checking {plural(clipIds.length, "clip")}…
        </div>
      )}
      {blocked.length > 0 && (
        <Alert kind="warn" title={`${plural(blocked.length, "clip")} can't be posted yet`}>
          <ul className="pub-list">
            {blocked.map((c) => (
              <li key={c.clip_id}>
                <Link to={`/clips/${c.clip_id}?tab=post`}>{c.name}</Link>: {c.problems.join(" ")}
              </li>
            ))}
          </ul>
        </Alert>
      )}
      {rows && n > 0 && (
        <>
          <div className="pub-grid">
            <section className="stack">
              <div className="field">
                <label htmlFor="pub-channel">Channel</label>
                <select id="pub-channel" className="select" value={channel} onChange={(e) => setChannel(e.target.value)}>
                  {channels.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                      {c.handle ? ` (${c.handle})` : ""}
                    </option>
                  ))}
                </select>
                {ch && ch.today > 0 && (
                  <span className="hint">
                    {plural(ch.today, "post")} today already (your limit is {status.daily_cap} a day)
                  </span>
                )}
              </div>
              <div className="field">
                <span className="label-text">When</span>
                <div className="seg" role="radiogroup" aria-label="When">
                  {(single
                    ? ([
                        ["all", "Now"],
                        ["spaced", "At a time"],
                      ] as const)
                    : ([
                        ["spaced", "Spaced out"],
                        ["sequence", "One after another"],
                        ["all", "All at once"],
                      ] as const)
                  ).map(([k, l]) => (
                    <button key={k} type="button" role="radio" aria-checked={mode === k} className={mode === k ? "active" : ""} onClick={() => setMode(k)}>
                      {l}
                    </button>
                  ))}
                </div>
                <span className="hint">
                  {mode === "spaced"
                    ? "Everything uploads now as private; YouTube makes each one public at its time, even if this Mac is off."
                    : mode === "sequence"
                      ? "Each upload starts when the one before it has finished."
                      : single
                        ? "Uploads now."
                        : `Up to ${status.parallel} upload together. A lot of posts at once can look like spam.`}
                </span>
              </div>
              {scheduling ? (
                <>
                  {!single && (
                    <div className="grid cols-2">
                      <div className="field">
                        <label htmlFor="pub-gap">Time between posts</label>
                        <select id="pub-gap" className="select" value={gap} onChange={(e) => setGap(+e.target.value)}>
                          {GAPS.map(([m, l]) => (
                            <option key={m} value={m}>
                              {l}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div className="field">
                        <label htmlFor="pub-cap">At most per day</label>
                        <input id="pub-cap" className="input" type="number" min={1} max={status.daily_cap} value={cap} onChange={(e) => setCap(Math.max(1, Math.min(status.daily_cap, Math.round(+e.target.value) || 1)))} />
                      </div>
                    </div>
                  )}
                  <div className="field">
                    <label htmlFor="pub-start">{single ? "Goes public" : "First one"}</label>
                    <div className="row wrap">
                      {!single && (
                        <div className="seg">
                          <button type="button" className={startNow ? "active" : ""} onClick={() => setStartNow(true)}>
                            Now
                          </button>
                          <button type="button" className={!startNow ? "active" : ""} onClick={() => setStartNow(false)}>
                            At
                          </button>
                        </div>
                      )}
                      {(single || !startNow) && <input id="pub-start" aria-label="Date and time" className="input pub-when" type="datetime-local" value={startAt} min={toLocalInput(Date.now() / 1000 + 360)} onChange={(e) => setStartAt(e.target.value)} />}
                    </div>
                  </div>
                  {!single && (
                    <div className="row wrap small">
                      <label className="check">
                        <input type="checkbox" checked={hoursOn} onChange={(e) => setHoursOn(e.target.checked)} />
                        <span>Only between</span>
                      </label>
                      {([0, 1] as const).map((k) => (
                        <select key={k} className="select pub-hour" disabled={!hoursOn} aria-label={k ? "Latest hour" : "Earliest hour"} value={hours[k]} onChange={(e) => setHours(k ? [hours[0], +e.target.value] : [+e.target.value, hours[1]])}>
                          {HOURS.filter((h) => (k ? h > 0 : h < 24)).map((h) => (
                            <option key={h} value={h}>
                              {hourLabel(h)}
                            </option>
                          ))}
                        </select>
                      ))}
                    </div>
                  )}
                </>
              ) : (
                <div className="field">
                  <span className="label-text">Who can see it</span>
                  <div className="seg" role="radiogroup" aria-label="Who can see it">
                    {(["private", "unlisted", "public"] as const).map((v) => (
                      <button key={v} type="button" role="radio" aria-checked={visibility === v} className={visibility === v ? "active" : ""} onClick={() => setVisibility(v)}>
                        {v === "private" ? "Private" : v === "unlisted" ? "Unlisted" : "Public"}
                      </button>
                    ))}
                  </div>
                  <span className="hint">{visibility === "private" ? "Only you. Look at it on YouTube, then press Make public." : visibility === "unlisted" ? "Anyone with the link. Press Make public when you're ready." : "Everyone, as soon as it's uploaded."}</span>
                </div>
              )}
            </section>
            <section className="stack">
              <Declarations v={decl} disclosure={rows.some((r) => r.clip.disclosure)} onChange={(p) => setDecl((d) => ({ ...d, ...p }))} />
              <div className="field">
                <label htmlFor="pub-cat">Category</label>
                <select id="pub-cat" className="select" value={category} onChange={(e) => setCategory(e.target.value)}>
                  {Object.entries(status.categories).map(([k, l]) => (
                    <option key={k} value={k}>
                      {l}
                    </option>
                  ))}
                </select>
              </div>
              {campaign && missing && <span className="tiny muted">Set these once for {campaign.name} in its Posting tab.</span>}
            </section>
          </div>
          <div className="row between wrap">
            <span className="section-title">{plural(n, "clip")}</span>
            {n > 1 && (
              <div className="seg">
                <button type="button" className={order === "list" ? "active" : ""} onClick={() => setOrder("list")}>
                  My order
                </button>
                <button type="button" className={order === "score" ? "active" : ""} onClick={() => setOrder("score")}>
                  Best score first
                </button>
              </div>
            )}
          </div>
          {planErr && <Alert kind="warn">{planErr}</Alert>}
          <div className="pub-clips">
            {shown.map((r, i) => {
              const bad = textProblem(r);
              return (
                <div className="pub-clip" key={r.clip.clip_id}>
                  <img src={media.thumb({ id: r.clip.clip_id, version: Math.round(r.clip.updated_at) })} alt="" onError={(e) => (e.currentTarget.style.visibility = "hidden")} />
                  <div className="stack sm" style={{ minWidth: 0 }}>
                    <div className="row between wrap" style={{ gap: 6 }}>
                      <span className="tiny muted">
                        {n > 1 && <b>{i + 1}. </b>}
                        {fmtDuration(r.clip.duration)}
                        {scheduling && <b className="pub-time">{!times ? " · …" : times[i] == null ? " · as soon as it's uploaded" : ` · ${fmtWhen(times[i]!)}`}</b>}
                      </span>
                      {n > 1 && (
                        <span className="row" style={{ gap: 2 }}>
                          <button type="button" className="btn sm ghost icon pub-up" aria-label={`Move “${r.title}” earlier`} title="Earlier" disabled={i === 0} onClick={() => move(i, -1)}>
                            <Icon name="chevronLeft" />
                          </button>
                          <button type="button" className="btn sm ghost icon pub-up" aria-label={`Move “${r.title}” later`} title="Later" disabled={i === n - 1} onClick={() => move(i, 1)}>
                            <Icon name="chevronRight" />
                          </button>
                          <button type="button" className="btn sm ghost icon" aria-label={`Leave out “${r.title}”`} title="Leave it out" onClick={() => leaveOut(r.clip.clip_id)}>
                            <Icon name="x" />
                          </button>
                        </span>
                      )}
                    </div>
                    <input className="input" aria-label="YouTube title" value={r.title} maxLength={200} onChange={(e) => set(r.clip.clip_id, { title: e.target.value })} />
                    {bad && <span className="tiny danger-text">{bad}</span>}
                    <details className="adv">
                      <summary>Description</summary>
                      <textarea className="textarea" rows={5} aria-label="YouTube description" value={r.description} onChange={(e) => set(r.clip.clip_id, { description: e.target.value })} style={{ marginTop: 8 }} />
                    </details>
                    {r.clip.warnings.map((w) => (
                      <span key={w} className="tiny warn-text">
                        {w}
                      </span>
                    ))}
                  </div>
                </div>
              );
            })}
          </div>
          {manual.length > 0 && (
            <label className="check pub-manual">
              <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
              <span className="stack" style={{ gap: 2 }}>
                <b className="small">I've done the steps only I can do</b>
                {manual.map((m) => (
                  <span className="small muted" key={m}>
                    · {m}
                  </span>
                ))}
              </span>
            </label>
          )}
        </>
      )}
      {rows && !n && !blocked.length && <p className="small muted">No clips left to post.</p>}
    </Modal>
  );
}

/** "Post to YouTube" for one or more clips; asks to connect first when no channel is ready. */
export function PublishButton({ clipIds, status, label, primary, disabled, title, onDone }: { clipIds: string[]; status: PostingStatus | null; label: string; primary?: boolean; disabled?: boolean; title?: string; onDone: () => Promise<void> | void }) {
  const [open, setOpen] = useState(false);
  if (!status) return null;
  if (!status.channels.some((c) => c.status === "connected"))
    return (
      <Link className="btn sm" to="/settings?view=basic#posting" title="Connect a YouTube channel to post from ClipStudio">
        <Icon name="link" /> {status.channels.length ? "Reconnect YouTube" : "Connect YouTube"}
      </Link>
    );
  return (
    <>
      <button className={`btn sm ${primary ? "primary" : ""}`} disabled={disabled} title={title} onClick={() => setOpen(true)}>
        <Icon name="upload" /> {label}
      </button>
      {open && <PublishDialog clipIds={clipIds} status={status} onClose={() => setOpen(false)} onDone={onDone} />}
    </>
  );
}

// -------------------------------------------------------------------------------- campaign defaults
export function YouTubeDefaults({ v, disclosure, onChange }: { v: YouTubeSpec; disclosure: boolean; onChange: (v: YouTubeSpec) => void }) {
  const st = usePostingStatus().data;
  return (
    <section className="card" style={{ gridColumn: "1 / -1" }}>
      <div className="card-head">
        <h2>YouTube</h2>
        <span className="small muted">how this campaign's Shorts are posted from ClipStudio</span>
      </div>
      <div className="card-body stack">
        {st && st.channels.length === 0 && (
          <Alert kind="info">
            <Link to="/settings?view=basic#posting">Connect a YouTube channel</Link> to post from here. Until then, post by hand from the queue.
          </Alert>
        )}
        <div className="pub-grid">
          <div className="stack">
            <div className="field">
              <label htmlFor="yt-channel">Channel</label>
              <select id="yt-channel" className="select" value={v.channel_id} onChange={(e) => onChange({ ...v, channel_id: e.target.value })}>
                <option value="">Choose when posting</option>
                {st?.channels.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
                {v.channel_id && st && !st.channels.some((c) => c.id === v.channel_id) && <option value={v.channel_id}>A disconnected channel</option>}
              </select>
            </div>
            <div className="grid cols-2">
              <div className="field">
                <label htmlFor="yt-vis">Who can see it</label>
                <select id="yt-vis" className="select" value={v.visibility} onChange={(e) => onChange({ ...v, visibility: e.target.value as Visibility })}>
                  <option value="private">Private (recommended)</option>
                  <option value="unlisted">Unlisted</option>
                  <option value="public">Public</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="yt-cat">Category</label>
                <select id="yt-cat" className="select" value={v.category} onChange={(e) => onChange({ ...v, category: e.target.value })}>
                  {Object.entries(st?.categories ?? { [v.category]: "…" }).map(([k, l]) => (
                    <option key={k} value={k}>
                      {l}
                    </option>
                  ))}
                </select>
              </div>
            </div>
            <span className="tiny muted">These fill the confirm dialog. Nothing is posted without it.</span>
          </div>
          <Declarations v={v} disclosure={disclosure} onChange={(p) => onChange({ ...v, ...p })} />
        </div>
      </div>
    </section>
  );
}

// -------------------------------------------------------------------------------- settings
export function PostingCard({ s, set }: { s: Settings; set: <K extends keyof Settings>(k: K, v: Settings[K]) => void }) {
  const toast = useToast();
  const { confirm } = useDialogs();
  const { hash } = useLocation();
  const [connecting, setConnecting] = useState<{ url: string; before: string; at: number; popup: boolean } | null>(null);
  const q = usePostingStatus(connecting ? 2000 : 15000);
  const st = q.data;
  const [id, setId] = useState("");
  const [secret, setSecret] = useState("");
  const [edit, setEdit] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const box = useRef<HTMLElement>(null);
  const loaded = !!st;
  useEffect(() => {
    if (hash === "#posting" && loaded) box.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [hash, loaded]);

  // the sign-in happens in another tab: notice when it finished
  const connected = (x: PostingStatus) => x.channels.filter((c) => c.status === "connected").map((c) => c.id).sort().join();
  useEffect(() => {
    if (!connecting || !st) return;
    if (connected(st) !== connecting.before) {
      setConnecting(null);
      toast("YouTube connected");
    } else if (Date.now() - connecting.at > 15 * 60_000) setConnecting(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [st, connecting]);

  const run = (key: string, fn: () => Promise<PostingStatus>, done?: string) =>
    attempt(toast, async () => {
      setBusy(key);
      try {
        q.setData(await fn());
        if (done) toast(done);
      } catch (e) {
        await q.refresh(); // e.g. a login that turned out to be expired
        throw e;
      } finally {
        setBusy(null);
      }
    });
  const connect = async () => {
    const tab = window.open("", "_blank"); // opened inside the click, so it isn't blocked
    setBusy("connect");
    try {
      const { url } = await api.connectYouTube();
      if (tab) {
        tab.opener = null;
        tab.location.href = url;
      }
      setConnecting({ url, before: st ? connected(st) : "", at: Date.now(), popup: !!tab });
    } catch (e) {
      tab?.close();
      toast((e as Error).message, "error");
    } finally {
      setBusy(null);
    }
  };
  const needsClient = !!st && (!st.client || edit);

  return (
    <section className="card" id="posting" ref={box}>
      <div className="card-head">
        <h2>Posting</h2>
        {st && st.channels.length > 0 && (
          <span className={`badge ${st.channels.some((c) => c.status === "connected") ? "success" : "warn"}`}>{plural(st.channels.filter((c) => c.status === "connected").length, "channel")} connected</span>
        )}
      </div>
      <div className="card-body stack">
        <p className="small muted" style={{ margin: 0 }}>
          Upload approved clips straight to YouTube Shorts. Clips go only to Google, only when you confirm. Your login stays in this Mac's Keychain.
        </p>
        {q.error && !st && <Alert kind="danger">{q.error}</Alert>}
        {!st && !q.error && <div className="skeleton" style={{ height: 80 }} />}
        {st?.paused && (
          <Alert kind="warn" title="Posting is paused">
            {st.paused}{" "}
            <button className="link-btn" onClick={() => run("resume", api.resumePosting)}>
              Resume
            </button>
          </Alert>
        )}
        {st?.channels.map((c) => (
          <div className="pub-channel" key={c.id}>
            <span className="stack" style={{ gap: 2, minWidth: 0 }}>
              <b className="ellipsis">
                {c.name} {c.handle && <span className="muted small">{c.handle}</span>}
              </b>
              <span className={`small ${c.status === "expired" ? "warn-text" : "muted"}`}>
                {c.status === "expired" ? c.error || "The login has expired. Reconnect it." : "Connected"}
                {c.waiting + c.uploading > 0 && ` · ${c.waiting + c.uploading} uploading`}
                {c.scheduled > 0 && ` · ${c.scheduled} scheduled`}
              </span>
            </span>
            <span className="row wrap" style={{ gap: 6 }}>
              {c.status === "expired" ? (
                <button className="btn sm primary" disabled={!!busy || !!connecting} onClick={connect}>
                  Reconnect
                </button>
              ) : (
                <button className="btn sm" disabled={!!busy} onClick={() => run(`test-${c.id}`, () => api.testChannel(c.id), "The login works")}>
                  {busy === `test-${c.id}` ? <Spinner /> : null} Test
                </button>
              )}
              <button
                className="btn sm ghost"
                disabled={!!busy}
                onClick={async () => {
                  const bits = [c.waiting ? `${plural(c.waiting, "clip")} waiting to upload will be cancelled.` : "", c.scheduled ? `${plural(c.scheduled, "scheduled clip")} will still go public. Change ${c.scheduled === 1 ? "it" : "them"} in YouTube Studio; Stop following on the clip takes it off ClipStudio's list.` : ""].filter(Boolean);
                  if (await confirm({ title: `Disconnect ${c.name}?`, body: `${bits.join(" ")} The login is deleted from this Mac. To also remove ClipStudio from your Google account, use myaccount.google.com → Security → Third-party connections.`.trim(), confirm: "Disconnect", danger: true })) run(`del-${c.id}`, () => api.disconnectChannel(c.id), "Disconnected");
                }}
              >
                Disconnect
              </button>
            </span>
          </div>
        ))}
        {st && needsClient && (
          <form
            className="stack sm"
            onSubmit={(e) => {
              e.preventDefault();
              run("client", () => api.setGoogleClient(id, secret), "Saved. Now connect your channel.").then((ok) => {
                if (ok) {
                  setId("");
                  setSecret("");
                  setEdit(false);
                }
              });
            }}
          >
            <details className="adv" open={!st.client}>
              <summary>One-time setup, about 10 minutes, free</summary>
              <ol className="pub-steps small">
                <li>
                  Open{" "}
                  <a href="https://console.cloud.google.com/projectcreate" target="_blank" rel="noreferrer">
                    Google Cloud
                  </a>{" "}
                  and create a project (any name).
                </li>
                <li>
                  Turn on{" "}
                  <a href="https://console.cloud.google.com/apis/library/youtube.googleapis.com" target="_blank" rel="noreferrer">
                    YouTube Data API v3
                  </a>{" "}
                  for it.
                </li>
                <li>
                  In{" "}
                  <a href="https://console.cloud.google.com/auth/overview" target="_blank" rel="noreferrer">
                    Google Auth Platform
                  </a>
                  , set up the app as <b>External</b>, and add your Google account under Audience → Test users.
                </li>
                <li>
                  Under Audience, press <b>Publish app</b> to try “In production”. In “Testing”, Google makes you sign in again every 7 days.
                </li>
                <li>
                  Under{" "}
                  <a href="https://console.cloud.google.com/auth/clients" target="_blank" rel="noreferrer">
                    Clients
                  </a>
                  , create an OAuth client of type <b>Desktop app</b>. Copy its ID and secret here.
                </li>
                <li>Connect. Google shows “unverified app” because it's your own: choose Advanced → Go to the app, and allow access.</li>
              </ol>
            </details>
            <div className="grid cols-2">
              <div className="field">
                <label htmlFor="g-id">Google client ID</label>
                <input id="g-id" className="input mono" autoComplete="off" spellCheck={false} value={id} onChange={(e) => setId(e.target.value)} placeholder="….apps.googleusercontent.com" />
              </div>
              <div className="field">
                <label htmlFor="g-secret">Client secret</label>
                <input id="g-secret" className="input mono" type="password" autoComplete="off" value={secret} onChange={(e) => setSecret(e.target.value)} />
              </div>
            </div>
            <div className="row wrap">
              <button className="btn sm primary" disabled={!id.trim() || !secret.trim() || !!busy}>
                {busy === "client" ? <Spinner /> : <Icon name="check" />} Save
              </button>
              {edit && (
                <button type="button" className="btn sm ghost" onClick={() => setEdit(false)}>
                  Cancel
                </button>
              )}
            </div>
          </form>
        )}
        {st?.client && !edit && (
          <>
            <div className="row wrap">
              <button className={`btn ${st.channels.length ? "sm" : "primary"}`} disabled={!!busy || !!connecting} onClick={connect}>
                {busy === "connect" || connecting ? <Spinner /> : <Icon name="link" />} {connecting ? "Waiting for Google…" : st.channels.length ? "Connect another channel" : "Connect YouTube"}
              </button>
              {connecting && (
                <button className="btn sm ghost" onClick={() => setConnecting(null)}>
                  Stop waiting
                </button>
              )}
              {!connecting && (
                <button className="link-btn small muted-link" onClick={() => setEdit(true)}>
                  Change the Google client ({st.client})
                </button>
              )}
            </div>
            {connecting && (
              <Alert kind="info">
                {connecting.popup ? "Finish signing in on the Google tab. If it didn't open, use this link: " : "Your browser blocked the Google tab. Open it here: "}
                <a href={connecting.url} target="_blank" rel="noreferrer">
                  Sign in with Google
                </a>{" "}
                <CopyButton text={connecting.url} label="Copy link" />
              </Alert>
            )}
          </>
        )}
        {st && st.channels.length > 0 && (
          <div className="grid cols-2">
            <div className="field">
              <label htmlFor="pub-day">Most clips per channel per day: {s.publish_daily_cap}</label>
              <input id="pub-day" type="range" min={1} max={50} value={s.publish_daily_cap} onChange={(e) => set("publish_daily_cap", +e.target.value)} />
              <span className="hint">A safety limit. Many near-identical posts a day can get a channel flagged.</span>
            </div>
            <div className="field">
              <label htmlFor="pub-par">Uploads at the same time: {s.publish_parallel}</label>
              <input id="pub-par" type="range" min={1} max={3} value={s.publish_parallel} onChange={(e) => set("publish_parallel", +e.target.value)} />
              <span className="hint">Uploads use the internet, not the processor, so they don't slow rendering much.</span>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
