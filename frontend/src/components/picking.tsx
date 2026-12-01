import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { fmtTime } from "../format";
import { usePoll } from "../hooks";
import type { Clip, PickState, Project, Settings } from "../types";
import { CopyButton } from "./campaign";
import { Icon } from "./Icon";
import { Alert, Spinner, attempt, plural, useDialogs, useToast } from "./ui";

const OPEN: PickState[] = ["waiting", "judging", "partly_picked"];
export const waitingForClaude = (p: Project) => OPEN.includes(p.pick_state ?? "none");

const timeOf = (ts: number) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

/** "Waiting for Claude" / "Claude is judging" / "partly picked", with Use rules instead and Release. */
export function PickBanner({ project, onChanged }: { project: Project; onChanged: () => void }) {
  const toast = useToast();
  const { confirm } = useDialogs();
  const open = waitingForClaude(project);
  const q = usePoll(() => (open ? api.pick(project.id) : Promise.resolve(null)), [project.id, project.pick_state], open ? 3000 : null);
  const [busy, setBusy] = useState(false);
  const pick = q.data;
  useEffect(() => {
    if (pick && pick.state !== project.pick_state) onChanged(); // Claude moved it on: refresh the page
  }, [pick?.state]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!open || !pick) return null;
  const useRules = async () => {
    if (!(await confirm({ title: "Pick clips without Claude?", body: "ClipStudio's own ranking picks the clips from the same shortlist and makes them now. A Claude chat working on this video loses it.", confirm: "Use rules instead" }))) return;
    setBusy(true);
    try {
      const r = await api.pickLocal(project.id);
      toast(`${plural(r.created, "clip")} made${r.verify.needs_you.length ? `, ${r.verify.needs_you.length} need you` : ""}.`);
      onChanged();
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(false);
    }
  };
  const release = () => attempt(toast, async () => (await api.pickRelease(project.id), onChanged()));
  const buttons = (
    <div className="row wrap" style={{ marginTop: 10 }}>
      <button className="btn sm" onClick={useRules} disabled={busy}>
        {busy ? <Spinner /> : <Icon name="zap" />} Use rules instead
      </button>
      {pick.lease_until && (
        <button className="btn sm ghost" onClick={release}>
          <Icon name="x" /> Release
        </button>
      )}
    </div>
  );
  if (pick.state === "judging")
    return (
      <Alert kind="info" title={`Claude is judging${pick.round ? ` (round ${pick.round})` : ""}`}>
        {plural(pick.judged, "card")} judged, {plural(pick.clips, "clip")} saved so far.{pick.lease_until ? ` The chat holds this video until ${timeOf(pick.lease_until)}.` : ""}
        {buttons}
      </Alert>
    );
  return (
    <Alert kind={pick.state === "partly_picked" ? "warn" : "info"} title={pick.state === "partly_picked" ? "Partly picked by Claude" : "Waiting for Claude"}>
      {pick.state === "partly_picked" ? (
        <>The last chat stopped before finishing. Its {plural(pick.clips, "clip")} are saved and rendering; the next chat continues where it left off.</>
      ) : (
        <>
          {plural(pick.cards, "card")} ready ({pick.mode === "full" ? "full read" : "cards"}, about {pick.est_tokens.toLocaleString()} tokens). In Claude Desktop, say:
        </>
      )}
      <div className="row wrap" style={{ marginTop: 8 }}>
        <code className="small">{pick.prompt}</code>
        <CopyButton text={pick.prompt} />
      </div>
      {buttons}
    </Alert>
  );
}

/** Clips the checks couldn't settle on their own (verify stage), with the suggestion. */
export function NeedsYouList({ clips }: { clips: Clip[] }) {
  const items = clips.filter((c) => c.needs_you);
  if (!items.length) return null;
  return (
    <Alert kind="warn" title={`${plural(items.length, "clip")} need you`}>
      <div className="stack sm">
        {items.map((c) => (
          <div key={c.id} className="row wrap">
            <Link to={`/clips/${c.id}`}>
              <b>#{c.rank}</b> {c.title || "Untitled"}
            </Link>
            <span className="small">
              {c.needs_you!.reason}
              {c.needs_you!.suggest ? ` · try: ${c.needs_you!.suggest}` : ""}
            </span>
          </div>
        ))}
      </div>
    </Alert>
  );
}

/** Moments Claude dropped, with its reason; "Bring back" makes a clip (a lesson for the ranker). */
export function SkippedDrawer({ projectId, onRestored }: { projectId: string; onRestored: () => void }) {
  const toast = useToast();
  const q = usePoll(() => api.skipped(projectId), [projectId]);
  const [open, setOpen] = useState(false);
  const items = q.data?.skipped ?? [];
  if (!items.length) return null;
  return (
    <section className="card">
      <button className="card-head" style={{ width: "100%", background: "none", border: 0, cursor: "pointer", textAlign: "left" }} onClick={() => setOpen(!open)} aria-expanded={open}>
        <h2>{items.some((s) => s.note) ? "Skipped moments" : "Claude skipped"} ({items.length})</h2>
        <span className="small muted">{open ? "Hide" : "Show the moments that didn't become clips"}</span>
      </button>
      {open && (
        <div className="card-body stack sm">
          {items.map((s) => (
            <div key={s.id} className="row wrap" style={{ alignItems: "flex-start" }}>
              <span className="mono small">
                {fmtTime(s.t0)}–{fmtTime(s.t1)}
              </span>
              <span className="badge">{s.note || s.code || "not chosen"}</span>
              <span className="small muted" style={{ flex: 1, minWidth: 200 }}>
                {s.snippet}
              </span>
              <button className="btn sm" onClick={() => attempt(toast, async () => (await api.restoreCandidate(projectId, s.id), toast("Brought back as a clip"), q.reload(), onRestored()))}>
                <Icon name="refresh" /> Bring back
              </button>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

const PICKER_LABEL: Record<string, string> = { claude: "Claude", local: "ClipStudio rules", rescued: "brought back", auto: "ClipStudio rules", manual: "by hand", ai: "AI picks" };

/** Who found a clip's moment and, for Claude's picks, why it was kept. */
export function PickChips({ clip: c }: { clip: Clip }) {
  if (!c.found_by?.length && !c.claude_why) return null;
  return (
    <div className="stack sm" style={{ gap: 2 }}>
      {!!c.found_by?.length && (
        <div className="row wrap" style={{ gap: 4 }} title="Which detectors nominated this moment">
          <span className="tiny muted">found by</span>
          {c.found_by.map((f) => (
            <span key={f} className="badge">
              {f}
            </span>
          ))}
          {c.picker && <span className="tiny muted">· picked by {PICKER_LABEL[c.picker] ?? c.picker}</span>}
        </div>
      )}
      {c.claude_why && <span className="tiny muted">Claude: {c.claude_why}</span>}
    </div>
  );
}

/** Editor: why this moment, the needs-you note, and the start/end options from the boundary stage. */
export function ClipPickPanel({ clip, onChanged, blocked }: { clip: Clip; onChanged: (c: Clip) => void; /** why the cut can't be changed right now */ blocked?: string }) {
  const toast = useToast();
  const q = usePoll(() => (clip.candidate_id ? api.candidates(clip.project_id) : Promise.resolve(null)), [clip.project_id, clip.candidate_id]);
  const cand = useMemo(() => q.data?.candidates.find((x) => x.id === clip.candidate_id), [q.data, clip.candidate_id]);
  if (!clip.candidate_id && !clip.needs_you && !clip.claude_why) return null;
  const set = (edge: "start" | "end", t: number) => attempt(toast, async () => onChanged(await api.patchClip(clip.id, { [edge]: t })));
  return (
    <div className="stack sm">
      {clip.needs_you && (
        <Alert kind="warn" title="Needs you">
          {clip.needs_you.reason}
          {clip.needs_you.suggest ? ` Try: ${clip.needs_you.suggest}.` : ""}
        </Alert>
      )}
      <PickChips clip={clip} />
      {cand && (cand.start_opts.length > 1 || cand.end_opts.length > 1) && (
        <div className="stack sm">
          <span className="tiny muted">Cut options for this moment ({cand.id}):{blocked ? ` ${blocked}.` : ""}</span>
          <div className="row wrap" style={{ gap: 4 }}>
            {cand.start_opts.filter((o) => !o.cold_open).map((o) => (
              <button key={o.id} className={`btn sm ${Math.abs(o.t - clip.start) < 0.05 ? "primary" : ""}`} disabled={!!blocked} onClick={() => set("start", o.t)} title={`Start at ${o.label}`}>
                start {o.id} · {fmtTime(o.t)}
              </button>
            ))}
            {cand.end_opts.map((o) => (
              <button key={o.id} className={`btn sm ${Math.abs(o.t - clip.end) < 0.05 ? "primary" : ""}`} disabled={!!blocked} onClick={() => set("end", o.t)} title={`End at ${o.label}`}>
                end {o.id} · {fmtTime(o.t)}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

/** Settings: who picks clips, connecting Claude Desktop, reading mode and measured usage. */
export function WhoPicksCard({ s, set, advanced }: { s: Settings; set: <K extends keyof Settings>(k: K, v: Settings[K]) => void; advanced: boolean }) {
  const toast = useToast();
  const conn = usePoll(api.connector, []);
  const usage = usePoll(api.directorUsage, []).data;
  const [installing, setInstalling] = useState(false);
  const c = conn.data;
  const install = async () => {
    setInstalling(true);
    try {
      const r = await api.installConnector();
      toast(`${r.next}${r.backup ? " (your old config was backed up)" : ""}`);
      conn.reload();
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setInstalling(false);
    }
  };
  return (
    <section className="card">
      <div className="card-head">
        <h2>Who picks clips</h2>
      </div>
      <div className="card-body stack">
        {(
          [
            ["rules", "ClipStudio rules", "Clips are picked on this Mac by the built-in ranking, as before. No AI needed."],
            ["claude", "Claude Desktop", "ClipStudio shortlists the best moments, then Claude judges them and writes the hooks. New videos wait until you ask Claude."],
          ] as const
        ).map(([k, title, desc]) => (
          <label key={k} className={`hook-option ${s.picker === k ? "active" : ""}`}>
            <input type="radio" name="picker" checked={s.picker === k} onChange={() => set("picker", k)} />
            <span className="stack sm" style={{ gap: 2 }}>
              <strong>{title}</strong>
              <span className="small muted">{desc}</span>
            </span>
          </label>
        ))}
        {s.picker === "claude" && (
          <div className="stack sm">
            <div className="divider" />
            <strong>Connect Claude Desktop</strong>
            {!c ? (
              <Spinner />
            ) : (
              <>
                <span className="small">
                  {c.installed ? "✓ The connector is in Claude Desktop's config." : "Not connected yet."}
                  {c.last_call ? ` Last call: ${c.last_call.tool} at ${timeOf(c.last_call.at)}.` : " Claude hasn't called ClipStudio yet."}
                </span>
                {!c.mcp_installed && <Alert kind="warn">The connector needs the <code>mcp</code> Python package: run <code>cd backend &amp;&amp; uv sync</code>, then restart ClipStudio.</Alert>}
                <div className="row wrap">
                  <button className="btn sm primary" onClick={install} disabled={installing}>
                    {installing ? <Spinner /> : <Icon name="link" />} {c.installed ? "Re-install" : "Install"}
                  </button>
                  <CopyButton text={JSON.stringify(c.config, null, 2)} label="Copy config" />
                </div>
                <span className="hint">Writes {c.config_path} (backed up first). Quit and reopen Claude Desktop afterwards.</span>
              </>
            )}
            {usage?.last5.n ? (
              <span className="small muted">
                Last {usage.last5.n} jobs: about {(usage.last5.avg_tokens ?? 0).toLocaleString()} tokens and {usage.last5.avg_calls} calls each (estimates).
              </span>
            ) : null}
          </div>
        )}
        {advanced && (
          <div className="grid cols-2">
            <div className="field">
              <label>How Claude reads a video</label>
              <select className="select" value={s.director_mode} onChange={(e) => set("director_mode", e.target.value as Settings["director_mode"])}>
                <option value="auto">Automatic (cards for long gameplay, full read for talk)</option>
                <option value="cards">Cards: a shortlist of moments (fewer tokens)</option>
                <option value="full">Full read: the whole transcript</option>
              </select>
            </div>
            <div className="field">
              <label>Cards per video: {s.cards_per_video}</label>
              <input type="range" min={12} max={40} value={s.cards_per_video} onChange={(e) => set("cards_per_video", +e.target.value)} />
            </div>
            <label className="check">
              <input type="checkbox" checked={s.shadow_candidates} onChange={(e) => set("shadow_candidates", e.target.checked)} />
              <span>Record every candidate moment (helps learning)</span>
            </label>
            <label className="check">
              <input type="checkbox" checked={s.learn} onChange={(e) => set("learn", e.target.checked)} />
              <span>Learn from what I approve, trim, delete and post</span>
            </label>
          </div>
        )}
      </div>
    </section>
  );
}
