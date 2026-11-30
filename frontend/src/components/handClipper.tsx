/** Clip by hand: play the video, set where a clip starts and ends, mark any logo to remove, write and
 * style the hook. The app adds the captions, the hook and the campaign logo — nothing picks for you. */
import { useEffect, useRef, useState } from "react";
import { api, media, type NewClip } from "../api";
import { useHotkeys, usePoll } from "../hooks";
import type { Clip, EraseBox, HookDesign, Project } from "../types";
import { HookDesigner } from "./hookDesigner";
import { Icon } from "./Icon";
import { BoxCanvas, BoxList, fmtAt } from "./logoRemover";
import { Alert, Spinner, useToast } from "./ui";

const MIN_LEN = 3;
const MAX_LEN = 180;

/** "1:28.5" or "88.5" → seconds */
const parse = (v: string) => {
  const m = v.trim().match(/^(?:(\d+):)?(\d+(?:\.\d+)?)$/);
  return m ? (m[1] ? +m[1] * 60 : 0) + +m[2] : NaN;
};

export function HandClipper({ project: p, clips, onAdded, onReprocess }: { project: Project; clips: Clip[]; onAdded: () => void; onReprocess: () => void }) {
  const toast = useToast();
  const video = useRef<HTMLVideoElement>(null);
  const stopAt = useRef<number | null>(null);
  const camp = usePoll(() => (p.campaign_id ? api.campaign(p.campaign_id) : Promise.resolve(null)), [p.campaign_id]).data;
  const [time, setTime] = useState(0);
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [hook, setHook] = useState("");
  const [boxes, setBoxes] = useState<EraseBox[]>([]); // kept for the next clip: a watermark usually stays put
  const [marking, setMarking] = useState(false);
  const [design, setDesign] = useState<HookDesign | null>(null); // null = the campaign's
  const [busy, setBusy] = useState<"add" | "preview" | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [broken, setBroken] = useState(false);
  useEffect(() => () => void (preview && URL.revokeObjectURL(preview)), [preview]);
  // a preview of earlier settings would mislead
  useEffect(() => setPreview(null), [start, end, hook, boxes, design]);

  const duration = p.duration ?? 0;
  const s = parse(start);
  const e = parse(end);
  const length = e - s;
  const valid = !isNaN(length) && length >= MIN_LEN && length <= MAX_LEN && e <= duration + 0.1;
  const limits = camp?.brief;
  const outside = valid && !!limits && ((!!limits.min_duration && length < limits.min_duration) || (!!limits.max_duration && length > limits.max_duration));
  const game43 = limits?.layout === "game43";
  const shown = design ?? limits?.hook_overlay.design ?? null;

  const now = () => video.current?.currentTime ?? 0;
  const seek = (t: number) => {
    if (video.current) video.current.currentTime = Math.max(0, Math.min(duration, t));
  };
  const markStart = () => setStart(fmtAt(now()));
  const markEnd = () => setEnd(fmtAt(now()));
  useHotkeys({ i: markStart, o: markEnd, ",": () => seek(now() - 0.1), ".": () => seek(now() + 0.1) });

  const body = (): NewClip => ({ start: s, end: Math.min(e, duration), snap: false, hook: hook.trim() || undefined, hook_design: game43 && !hook.trim() ? null : design, erase: boxes });
  const showPreview = async () => {
    setBusy("preview");
    try {
      const at = now();
      const t = at >= s && at <= e ? at : s + 0.5;
      setPreview(URL.createObjectURL(await api.previewNewClip(p.id, { ...body(), t })));
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(null);
    }
  };
  const add = async () => {
    setBusy("add");
    try {
      await api.addClip(p.id, { ...body(), render: true });
      toast(`Clip ${fmtAt(s)}–${fmtAt(e)} added and rendering`);
      setStart("");
      setEnd("");
      setHook("");
      setPreview(null);
      // the marks stay for the next clip, but their times belonged to this one: they apply to the whole next clip
      setBoxes((list) => list.map((b) => ({ ...b, t0: null, t1: null })));
      onAdded();
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(null);
    }
  };

  if (p.video_mode !== "full")
    return (
      <Alert kind="warn" title="The full video isn't downloaded">
        Choosing clips by hand needs the whole video.
        <div style={{ marginTop: 10 }}>
          <button className="btn sm" onClick={onReprocess}>
            <Icon name="download" /> Download it
          </button>
        </div>
      </Alert>
    );

  const ratio = p.width && p.height ? p.width / p.height : 16 / 9;
  return (
    <section className="card">
      <div className="card-head">
        <h2>Choose your clips</h2>
        <span className="small muted">You set the times; the app adds captions, the hook and the logo</span>
      </div>
      <div className="card-body hand-grid">
        <div className="stack sm" style={{ minWidth: 0 }}>
          <div className="hand-video" style={{ aspectRatio: String(ratio), maxWidth: `calc(62vh * ${ratio})` }}>
            <video
              ref={video}
              src={media.source(p.id)}
              controls={!marking}
              preload="metadata"
              playsInline
              onError={() => setBroken(true)}
              onPause={() => (stopAt.current = null)}
              onSeeking={() => {
                const t = now();
                if (stopAt.current != null && (t < s - 0.3 || t > stopAt.current + 0.3)) stopAt.current = null;
              }}
              onTimeUpdate={() => {
                const t = now();
                setTime(t);
                if (stopAt.current != null && t >= stopAt.current) {
                  stopAt.current = null;
                  video.current?.pause();
                }
              }}
            />
            <BoxCanvas boxes={boxes} onChange={setBoxes} drawing={marking} />
          </div>
          {broken && <Alert kind="danger">This browser can't play the video file. Try Chrome or Safari.</Alert>}
          <input type="range" min={0} max={duration} step={0.1} value={time} aria-label="Position in the video" onChange={(ev) => (seek(+ev.target.value), setTime(+ev.target.value))} />
          <div className="row wrap" style={{ gap: 6 }}>
            <button className="btn sm" onClick={() => (video.current?.paused ? video.current.play() : video.current?.pause())}>
              <Icon name="play" /> Play / pause
            </button>
            {[-5, -1, -0.1, 0.1, 1, 5].map((d) => (
              <button key={d} className="btn ghost sm" onClick={() => seek(now() + d)}>
                {d > 0 ? "+" : ""}
                {d}s
              </button>
            ))}
            <span className="small muted mono">
              {fmtAt(time)} / {fmtAt(duration)}
            </span>
          </div>
          {preview && (
            <div className="stack sm">
              <div className="row between">
                <strong className="small">Preview of the finished frame</strong>
                <button className="link-btn small" onClick={() => setPreview(null)}>
                  Close
                </button>
              </div>
              <img src={preview} alt="How the clip will look" className="hand-preview" />
            </div>
          )}
        </div>

        <div className="stack">
          <div className="stack sm">
            <strong>1. Start and end</strong>
            <div className="grid cols-2">
              <div className="field">
                <label htmlFor="hand-start">Start</label>
                <div className="row" style={{ gap: 6 }}>
                  <input id="hand-start" className="input" value={start} placeholder="0:00.0" onChange={(ev) => setStart(ev.target.value)} />
                  <button className="btn sm" onClick={markStart} title="Use the current moment (I)">
                    Set (I)
                  </button>
                </div>
              </div>
              <div className="field">
                <label htmlFor="hand-end">End</label>
                <div className="row" style={{ gap: 6 }}>
                  <input id="hand-end" className="input" value={end} placeholder="0:30.0" onChange={(ev) => setEnd(ev.target.value)} />
                  <button className="btn sm" onClick={markEnd} title="Use the current moment (O)">
                    Set (O)
                  </button>
                </div>
              </div>
            </div>
            <div className="row wrap" style={{ gap: 8 }}>
              <button
                className="btn sm"
                disabled={!valid}
                onClick={() => {
                  seek(s);
                  stopAt.current = e;
                  video.current?.play();
                }}
              >
                <Icon name="play" /> Play this part
              </button>
              {valid && <span className="small muted">{length.toFixed(1)} seconds</span>}
              {(start || end) && !valid && <span className="small" style={{ color: "var(--warn)" }}>A clip is {MIN_LEN} s to {MAX_LEN / 60} min and inside the video.</span>}
              {outside && (
                <span className="small" style={{ color: "var(--warn)" }}>
                  The campaign asks for {limits?.min_duration ?? "any"}–{limits?.max_duration ?? "any"} s.
                </span>
              )}
            </div>
          </div>

          <div className="stack sm">
            <strong>2. Logo already in the video</strong>
            <div className="row wrap">
              <button
                className={`btn sm ${marking ? "on" : ""}`}
                aria-pressed={marking}
                onClick={() => {
                  video.current?.pause();
                  setMarking((m) => !m);
                }}
              >
                <Icon name="crop" /> {marking ? "Done marking" : "Remove existing logo"}
              </button>
              <span className="small muted">
                {marking ? "Drag a box tightly around the logo on the video." : boxes.length ? `${boxes.length} marked, kept for the next clip too (for its whole length).` : "Only if the video already carries someone's logo."}
              </span>
            </div>
            <BoxList boxes={boxes} onChange={setBoxes} now={now} />
          </div>

          <div className="stack sm">
            <strong>3. Hook</strong>
            <input className="input" value={hook} maxLength={160} aria-label="Hook text" placeholder="e.g. He *never* saw this coming" onChange={(ev) => setHook(ev.target.value)} />
            {game43 ? (
              <span className="small muted">This campaign uses Gaming 4:3, which shows no title. Leave this empty for no title; write a hook (or pick a style below) only if you want one on this clip.</span>
            ) : (
              <span className="small muted">Leave it empty and the app writes one from the words spoken in the clip.</span>
            )}
            {limits && !limits.hook_overlay.enabled && !hook.trim() && <span className="small muted">This campaign's hook is off; typing one turns it on for this clip.</span>}
            <details>
              <summary className="small">Hook style{design ? " (changed for your next clips)" : " (the campaign's)"}</summary>
              <div style={{ marginTop: 10 }}>
                <HookDesigner value={shown} onChange={setDesign} sample={hook} allowClassic backdrop={media.frame(p.id)} />
                {design && (
                  <button className="link-btn small" onClick={() => setDesign(null)}>
                    Back to the campaign's style
                  </button>
                )}
              </div>
            </details>
          </div>

          <div className="row wrap">
            <button className="btn" disabled={!valid || !!busy} onClick={showPreview}>
              {busy === "preview" ? <Spinner /> : <Icon name="film" />} Preview
            </button>
            <button className="btn primary" disabled={!valid || !!busy} onClick={add}>
              {busy === "add" ? <Spinner /> : <Icon name="scissors" />} Add clip &amp; render
            </button>
            <span className="small muted">{clips.length ? `${clips.length} made so far, below.` : ""}</span>
          </div>
        </div>
      </div>
    </section>
  );
}
