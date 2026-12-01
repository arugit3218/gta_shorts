/** Edit many clips at once: titles, captions, editing, end text and format. Only the settings you touch are
 * sent; everything else stays as each clip has it. */
import { useState, type ReactNode } from "react";
import { api, media, type BulkChange } from "../api";
import { usePoll } from "../hooks";
import type { CaptionStyle, Clip, DesignPatch, EndTextSpec, HookDesign, Layout, Polish, Project } from "../types";
import { LAYOUT_OPTIONS } from "./framing";
import { HookDesigner, HookPreviewImg } from "./hookDesigner";
import { Icon } from "./Icon";
import { DEFAULT_POLISH, END_TEMPLATES, HookStylePicker, PolishControls } from "./polish";
import { OnYouTubeNote } from "./publish";
import { Alert, Modal, Spinner, plural, useToast } from "./ui";

type Scope = "selected" | "unrejected" | "approved" | "all";
type Tab = "title" | "captions" | "editing" | "end" | "format";

interface Changes {
  show?: boolean;
  wording?: "title" | "hook" | "custom";
  text: string;
  design?: HookDesign; // one new look for every clip
  adjust: DesignPatch; // parts of each clip's own look
  titleSeconds?: number;
  captions?: boolean;
  hideStart?: number; // no captions for the first N seconds (0 = show them all again)
  preset?: string;
  style: Partial<CaptionStyle>;
  position?: number | "auto";
  polish: Partial<Polish>;
  music?: "auto" | "none";
  sfx?: "auto" | "off";
  blur?: "auto" | "off";
  end: Partial<EndTextSpec>;
  layout?: Layout;
  aspect?: "9:16" | "1:1" | "16:9";
  height?: 720 | 1080;
}

const EMPTY: Changes = { text: "", adjust: {}, style: {}, polish: {}, end: {} };

/** Drop keys whose value is undefined ("Leave as is"), so they don't count as changes. */
function defined<T extends object>(o: T): T {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined)) as T;
}
const norm = (c: Changes): Changes => ({ ...c, adjust: defined(c.adjust), style: defined(c.style), polish: defined(c.polish), end: defined(c.end) });

/** What gets sent to the server for these changes. ``titleOn``: the title settings count (see ``titleActive``). */
function request(raw: Changes, titleOn = true): BulkChange {
  const c = norm(raw);
  const body: BulkChange = {};
  const edit: NonNullable<BulkChange["edit"]> = {};
  if (c.show === false) body.hook_source = "none";
  else if (titleOn) {
    const hook: NonNullable<NonNullable<BulkChange["edit"]>["hook_overlay"]> = {};
    if (c.show) hook.enabled = true;
    if (c.wording === "title" || c.wording === "hook") body.hook_source = c.wording;
    if (c.wording === "custom" && c.text.trim()) Object.assign(hook, { enabled: true, source: "custom", text: c.text.trim() });
    if (c.titleSeconds != null) hook.duration = c.titleSeconds;
    if (Object.keys(hook).length) edit.hook_overlay = hook;
    // a length only counts for a title that doesn't stay for the whole clip
    const timed = c.titleSeconds != null ? { whole_clip: false } : {};
    if (c.design) body.hook_design = { ...c.design, ...timed };
    else if (Object.keys(c.adjust).length || c.titleSeconds != null) body.design_patch = { ...c.adjust, ...timed };
  }
  if (c.captions != null) body.captions = c.captions;
  if (c.hideStart != null) edit.hide_caption_start = c.hideStart;
  if (c.preset) edit.caption_preset = c.preset;
  if (Object.keys(c.style).length) edit.caption_style = c.style;
  if (c.position === "auto") body.caption_position_auto = true;
  else if (c.position != null) body.caption_position = c.position;
  if (Object.keys(c.polish).length) edit.polish = c.polish;
  if (c.music) edit.music = c.music;
  if (c.sfx) edit.sfx = c.sfx;
  if (c.blur) edit.blur_burned = c.blur;
  if (Object.keys(c.end).length) edit.end_text = c.end;
  if (c.layout) body.layout = c.layout;
  if (c.aspect) body.aspect_ratio = c.aspect;
  if (c.height) body.output_height = c.height;
  if (Object.keys(edit).length) body.edit = edit;
  return body;
}

/** The changes in words, each with how to take it back. */
function summary(raw: Changes, titleOn = true): [string, Partial<Changes>][] {
  const c = norm(raw);
  const out: [string, Partial<Changes>][] = [];
  const add = (on: unknown, label: string, undo: Partial<Changes>) => on && out.push([label, undo]);
  add(c.show != null, c.show ? "Title shown" : "Title hidden", { show: undefined });
  if (c.show !== false && titleOn) {
    add(c.wording, `Title says: ${c.wording === "title" ? "clip title" : c.wording === "hook" ? "hook line" : "your text"}`, { wording: undefined });
    add(c.design, "New title look", { design: undefined });
    add(c.adjust.size != null, "Title size", { adjust: { ...c.adjust, size: undefined } });
    add(c.adjust.font, "Title font", { adjust: { ...c.adjust, font: undefined } });
    add(c.adjust.uppercase != null, "Title capitals", { adjust: { ...c.adjust, uppercase: undefined } });
    add(c.adjust.y !== undefined, "Title position", { adjust: { ...c.adjust, y: undefined } });
    add(c.adjust.whole_clip != null, "Title stays on screen", { adjust: { ...c.adjust, whole_clip: undefined } });
    add(c.titleSeconds != null, `Title shows ${c.titleSeconds}s`, { titleSeconds: undefined });
  }
  add(c.captions != null, c.captions ? "Captions on" : "Captions off", { captions: undefined });
  add(c.hideStart != null, c.hideStart ? `No captions for the first ${c.hideStart}s` : "Captions from the start", { hideStart: undefined });
  add(c.preset, "Caption look", { preset: undefined });
  for (const k of Object.keys(c.style) as (keyof CaptionStyle)[]) {
    const { [k]: _gone, ...rest } = c.style;
    add(true, `Caption ${k.replace(/_/g, " ")}`, { style: rest });
  }
  add(c.position != null, "Caption position", { position: undefined });
  for (const k of Object.keys(c.polish) as (keyof Polish)[]) {
    const { [k]: _gone, ...rest } = c.polish;
    add(true, `Editing: ${k.replace(/_/g, " ")}`, { polish: rest });
  }
  add(c.music, "Music", { music: undefined });
  add(c.sfx, "Sound effects", { sfx: undefined });
  add(c.blur, "Source caption blur", { blur: undefined });
  add(Object.keys(c.end).length > 0, "End text", { end: {} });
  add(c.layout, "Framing", { layout: undefined });
  add(c.aspect, `Shape ${c.aspect}`, { aspect: undefined });
  add(c.height, `${c.height}p`, { height: undefined });
  return out;
}

/** Choose a value, or leave each clip as it is. */
function Pick<T>({ label, value, options, onChange }: { label: string; value: T | undefined; options: [NoInfer<T>, string][]; onChange: (v: NoInfer<T> | undefined) => void }) {
  return (
    <div className="field">
      <span className="label-text">{label}</span>
      <div className="seg" role="group" aria-label={label}>
        <button type="button" className={value === undefined ? "active" : ""} onClick={() => onChange(undefined)}>
          Leave as is
        </button>
        {options.map(([v, l]) => (
          <button key={String(v)} type="button" className={value === v ? "active" : ""} onClick={() => onChange(v)}>
            {l}
          </button>
        ))}
      </div>
    </div>
  );
}

function Slider({ id, label, shown, value, min, max, step, onChange }: { id: string; label: string; shown: ReactNode; value: number; min: number; max: number; step: number; onChange: (v: number) => void }) {
  return (
    <div className="field">
      <label htmlFor={id}>
        {label}: {shown}
      </label>
      <input id={id} type="range" min={min} max={max} step={step} value={value} onChange={(e) => onChange(+e.target.value)} />
    </div>
  );
}

export function BulkEditDialog({ project, clips, selected, onClose, onDone }: { project: Project; clips: Clip[]; selected: string[]; onClose: () => void; onDone: () => void }) {
  const toast = useToast();
  const [tab, setTab] = useState<Tab>("title");
  const [c, setC] = useState<Changes>(EMPTY);
  const [scope, setScope] = useState<Scope>(selected.length ? "selected" : "unrejected");
  const [render, setRender] = useState(true);
  const [busy, setBusy] = useState(false);
  const presetsQ = usePoll(api.captionPresets, []);
  const presets = presetsQ.data;
  const stylesQ = usePoll(api.hookStyles, []);
  const titleStyles = stylesQ.data;
  const set = (p: Partial<Changes>) => setC((old) => ({ ...old, ...p }));

  const targets = clips.filter((x) => (scope === "selected" ? selected.includes(x.id) : scope === "approved" ? x.status === "approved" : scope === "unrejected" ? x.status !== "rejected" : true));
  // controls start from the first clip's settings
  const first = targets[0] ?? clips[0];
  const f = first?.features;
  const ownDesign = f?.hook_overlay.design ?? titleStyles?.presets.find((p) => p.key === "classic_white")?.design;
  const look = c.design ?? (ownDesign ? ({ ...ownDesign, ...Object.fromEntries(Object.entries(c.adjust).filter(([, v]) => v !== undefined)) } as HookDesign) : undefined);
  const sample = (c.wording === "custom" ? c.text : c.wording === "hook" ? first?.hook || first?.title : first?.title || first?.hook) || "He steals the whole *safe*";
  const backdrop = media.frame(project.id);
  const base = presets?.[c.preset ?? first?.edit.caption_preset ?? ""];
  const style = base ? ({ ...base, ...(c.preset ? {} : first?.edit.caption_style), ...c.style } as CaptionStyle) : null;
  const capY = typeof c.position === "number" ? c.position : (f?.text_layout?.caption_position ?? style?.position ?? 0.7);
  const polish = { ...DEFAULT_POLISH, ...f?.polish, ...c.polish };
  const end = { enabled: false, text: "", duration: 2.5, style: "dark", look: "overlay", ...f?.end_text, ...c.end } as EndTextSpec;
  // Gaming 4:3 has no title by itself: any title setting would turn it on, so they only count after an explicit Show
  const game43 = targets.some((x) => (c.layout ?? x.edit?.layout) === "game43");
  const titleOn = c.show === true || (c.show === undefined && !game43);
  const classicTargets = targets.some((x) => !x.features?.hook_overlay.design);
  const changes = summary(c, titleOn);
  const body = request(c, titleOn);
  const ready = Object.keys(body).length > 0 && targets.length > 0;

  const go = async () => {
    setBusy(true);
    try {
      // only clips that already have a video re-render; the others pick the changes up when they're rendered
      const withVideo = render ? targets.filter((x) => x.has_video).map((x) => x.id) : [];
      const without = targets.filter((x) => !withVideo.includes(x.id)).map((x) => x.id);
      let updated = 0;
      let rendering = 0;
      let part = "";
      try {
        if (withVideo.length) {
          part = "the clips with a video";
          const r = await api.bulkClips(project.id, { ...body, ids: withVideo, render: true });
          updated += r.updated;
          rendering += r.rendering;
        }
        if (without.length) {
          part = "the clips without a video";
          updated += (await api.bulkClips(project.id, { ...body, ids: without, render: false })).updated;
        }
      } catch (e) {
        // a first part may already have changed: refresh so the page isn't stale, and say what happened
        if (updated || rendering) {
          onDone();
          toast(`Changed ${plural(updated, "clip")} with a video, but ${part} failed: ${(e as Error).message}`, "error");
        } else toast((e as Error).message, "error");
        setBusy(false);
        return;
      }
      toast(updated ? `Changed ${plural(updated, "clip")}${rendering ? `, ${rendering} re-rendering` : ""}` : "Nothing to change: those clips already use this");
      onDone();
      onClose();
    } catch (e) {
      toast((e as Error).message, "error");
      setBusy(false);
    }
  };

  return (
    <Modal
      wide
      title="Edit clips"
      onClose={onClose}
      dirty={changes.length > 0}
      actions={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary" onClick={go} disabled={busy || !ready}>
            {busy ? <Spinner /> : <Icon name="check" />} Apply to {plural(targets.length, "clip")}
          </button>
        </>
      }
    >
      <div className="stack">
        <div className="field">
          <span className="label-text">Which clips</span>
          <div className="seg">
            {(
              [
                ...(selected.length ? ([["selected", `${selected.length} selected`]] as const) : []),
                ["unrejected", "All except rejected"],
                ["approved", "Approved only"],
                ["all", "Every clip"],
              ] as const
            ).map(([k, l]) => (
              <button key={k} className={scope === k ? "active" : ""} onClick={() => setScope(k)}>
                {l}
              </button>
            ))}
          </div>
          <span className="hint">Only the settings you change here are applied. Controls start at the first clip's values.</span>
        </div>

        <div className="tabs" role="tablist" aria-label="What to edit">
          {(
            [
              ["title", "Title"],
              ["captions", "Captions"],
              ["editing", "Editing & sound"],
              ["end", "End text"],
              ["format", "Framing & format"],
            ] as const
          ).map(([k, l]) => (
            <button key={k} role="tab" aria-selected={tab === k} className={tab === k ? "active" : ""} onClick={() => setTab(k)}>
              {l}
            </button>
          ))}
        </div>

        {tab === "title" && (
          <div className="stack">
            <Pick label="Title on the video" value={c.show} options={[[true, "Show"], [false, "Hide"]]} onChange={(show) => set({ show })} />
            {game43 && c.show === undefined && <span className="hint">Gaming 4:3 has no title unless one is set up on the clip. Choose Show to turn it on and change how it looks.</span>}
            {titleOn && (
              <>
                <Pick
                  label="What it says"
                  value={c.wording}
                  options={[
                    ["title", "Each clip's title"],
                    ["hook", "Each clip's hook line"],
                    ["custom", "Same text on all"],
                  ]}
                  onChange={(wording) => set({ wording })}
                />
                {c.wording === "custom" && <input className="input" value={c.text} maxLength={160} aria-label="Title text for every clip" placeholder="e.g. Wait for *it*" onChange={(e) => set({ text: e.target.value })} />}
                <Slider id="bulk-title-secs" label="Shows for" shown={c.titleSeconds != null ? `the first ${c.titleSeconds}s` : <span className="muted">left as is</span>} value={c.titleSeconds ?? f?.hook_overlay.duration ?? 3.5} min={1} max={10} step={0.5} onChange={(titleSeconds) => set({ titleSeconds, adjust: { ...c.adjust, whole_clip: undefined }, ...(c.design ? { design: { ...c.design, whole_clip: false } } : {}) })} />
                <div className="field">
                  <span className="label-text">Look</span>
                  <div className="seg">
                    <button type="button" className={!c.design ? "active" : ""} onClick={() => set({ design: undefined })}>
                      Keep each clip's look
                    </button>
                    <button type="button" className={c.design ? "active" : ""} disabled={!ownDesign} onClick={() => ownDesign && set({ design: look ?? ownDesign, adjust: {} })}>
                      One new look for all
                    </button>
                  </div>
                  {!ownDesign && <span className="hint">{stylesQ.error ? `Title looks didn't load: ${stylesQ.error}` : "Loading title looks…"}</span>}
                </div>
                {c.design ? (
                  <HookDesigner value={c.design} onChange={(design) => set({ design, ...(design.whole_clip ? { titleSeconds: undefined } : {}) })} sample={sample} backdrop={backdrop} />
                ) : (
                  look && (
                    <>
                      <div className="hd-stage hd-live" style={{ backgroundImage: `url(${backdrop})`, backgroundSize: "cover", backgroundPosition: "center" }}>
                        <HookPreviewImg text={sample} design={look} alt="How the first clip's title will look" />
                      </div>
                      <div className="grid cols-2">
                        <Slider id="bulk-title-size" label="Text size" shown={c.adjust.size != null ? `${Math.round(c.adjust.size * 1000)}` : <span className="muted">left as is</span>} value={look.size} min={0.018} max={0.07} step={0.001} onChange={(size) => set({ adjust: { ...c.adjust, size } })} />
                        <div className="field">
                          <label htmlFor="bulk-title-font">Font</label>
                          <select id="bulk-title-font" className="select" value={c.adjust.font ?? ""} onChange={(e) => set({ adjust: { ...c.adjust, font: (e.target.value || undefined) as DesignPatch["font"] } })}>
                            <option value="">Leave as is</option>
                            {titleStyles?.fonts.map((x) => (
                              <option key={x.key} value={x.key}>
                                {x.label}
                              </option>
                            ))}
                          </select>
                        </div>
                      </div>
                      <Pick label="Capital letters" value={c.adjust.uppercase} options={[[true, "ALL CAPITALS"], [false, "As written"]]} onChange={(uppercase) => set({ adjust: { ...c.adjust, uppercase } })} />
                      <Pick
                        label="Position"
                        value={c.adjust.y === undefined ? undefined : c.adjust.y === null ? "auto" : "set"}
                        options={[
                          ["auto", "Automatic (near the top)"],
                          ["set", "Choose"],
                        ]}
                        onChange={(v) => set({ adjust: { ...c.adjust, y: v === undefined ? undefined : v === "auto" ? null : (look.y ?? 0.12) } })}
                      />
                      {typeof c.adjust.y === "number" && <Slider id="bulk-title-y" label="Height" shown={`${Math.round(c.adjust.y * 100)}% from the top`} value={c.adjust.y} min={0.06} max={0.9} step={0.01} onChange={(y) => set({ adjust: { ...c.adjust, y } })} />}
                      <Pick label="Stays on screen" value={c.adjust.whole_clip} options={[[false, "First seconds"], [true, "Whole clip"]]} onChange={(whole_clip) => set({ adjust: { ...c.adjust, whole_clip }, ...(whole_clip ? { titleSeconds: undefined } : {}) })} />
                      {classicTargets && <span className="hint">Clips on the Classic look change to Classic white if you change size, font, position or whole clip.</span>}
                    </>
                  )
                )}
              </>
            )}
          </div>
        )}

        {tab === "captions" && !(style && presets) && (presetsQ.error ? <Alert kind="danger">Caption looks didn't load: {presetsQ.error}</Alert> : <div className="skeleton" style={{ height: 120 }} />)}
        {tab === "captions" && style && presets && (
          <div className="stack">
            <Pick label="Captions" value={c.captions} options={[[true, "On"], [false, "Off"]]} onChange={(captions) => set({ captions })} />
            <div className="stack sm">
              <Slider id="bulk-hide-start" label="Hide captions at the start" shown={c.hideStart == null ? <span className="muted">left as is</span> : c.hideStart === 0 ? "show from the start" : `none for the first ${c.hideStart}s`} value={c.hideStart ?? 0} min={0} max={10} step={0.5} onChange={(hideStart) => set({ hideStart })} />
              {c.hideStart != null && <button type="button" className="btn sm" onClick={() => set({ hideStart: undefined })}>Leave as is</button>}
              <span className="small muted">Words spoken in those first seconds get no caption; the captions carry on after that. 0 brings them all back.</span>
            </div>
            <div className="field">
              <label htmlFor="bulk-cap-preset">Caption look</label>
              <select id="bulk-cap-preset" className="select" value={c.preset ?? ""} onChange={(e) => set({ preset: e.target.value || undefined, style: {} })}>
                <option value="">Leave as is</option>
                {Object.entries(presets).map(([k, p]) => (
                  <option key={k} value={k}>
                    {p.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="grid cols-2">
              <Slider id="bulk-cap-size" label="Font size" shown={c.style.size != null ? `${Math.round(c.style.size * 1000) / 10}% of height` : <span className="muted">left as is</span>} value={style.size} min={0.025} max={0.09} step={0.002} onChange={(size) => set({ style: { ...c.style, size } })} />
              <Slider id="bulk-cap-words" label="Max words per caption" shown={c.style.max_words ?? <span className="muted">left as is</span>} value={style.max_words} min={1} max={10} step={1} onChange={(max_words) => set({ style: { ...c.style, max_words } })} />
              <Slider id="bulk-cap-outline" label="Outline" shown={c.style.outline != null ? Math.round(c.style.outline * 1000) / 10 : <span className="muted">left as is</span>} value={style.outline} min={0} max={0.015} step={0.001} onChange={(outline) => set({ style: { ...c.style, outline } })} />
              <div className="field">
                <label htmlFor="bulk-cap-anim">Animation</label>
                <select id="bulk-cap-anim" className="select" value={c.style.animation ?? ""} onChange={(e) => set({ style: { ...c.style, animation: (e.target.value || undefined) as CaptionStyle["animation"] | undefined } })}>
                  <option value="">Leave as is</option>
                  <option value="none">None (static lines)</option>
                  <option value="highlight">Highlight current word</option>
                  <option value="pop">Pop-in + highlight</option>
                  <option value="karaoke">Karaoke fill</option>
                  <option value="fade">Fade (cinematic)</option>
                </select>
              </div>
            </div>
            <div className="row wrap" style={{ gap: 18 }}>
              {(
                [
                  ["color", "Text"],
                  ["highlight_color", "Highlight"],
                  ["outline_color", "Outline"],
                ] as const
              ).map(([k, l]) => (
                <label key={k} className="row small" style={{ gap: 8 }}>
                  <input type="color" value={style[k]} onChange={(e) => set({ style: { ...c.style, [k]: e.target.value.toUpperCase() } })} /> {l}
                </label>
              ))}
            </div>
            <Pick label="Capital letters" value={c.style.uppercase} options={[[true, "ALL CAPITALS"], [false, "As written"]]} onChange={(uppercase) => set({ style: { ...c.style, uppercase } })} />
            <Pick
              label="Position"
              value={c.position === undefined ? undefined : c.position === "auto" ? "auto" : "set"}
              options={[
                ["auto", "Automatic"],
                ["set", "Choose"],
              ]}
              onChange={(v) => set({ position: v === undefined ? undefined : v === "auto" ? "auto" : Math.min(0.92, Math.max(0.1, capY)) })}
            />
            {typeof c.position === "number" && <Slider id="bulk-cap-y" label="Height" shown={`${Math.round(c.position * 100)}% from the top`} value={c.position} min={0.1} max={0.92} step={0.01} onChange={(position) => set({ position })} />}
          </div>
        )}

        {tab === "editing" && (
          <div className="stack">
            <span className="hint">These show the first clip's settings. Click an option to apply it to all the chosen clips.</span>
            <PolishControls value={polish} onChange={(p) => set({ polish: { ...c.polish, ...p } })} designedHook />
            <Pick label="Background music" value={c.music} options={[["auto", "Automatic"], ["none", "None"]]} onChange={(music) => set({ music })} />
            <Pick label="Sound effects" value={c.sfx} options={[["auto", "Automatic"], ["off", "Off"]]} onChange={(sfx) => set({ sfx })} />
            <Pick label="Blur the video's own captions" value={c.blur} options={[["auto", "Automatic"], ["off", "Off"]]} onChange={(blur) => set({ blur })} />
            {project.campaign_id && <span className="hint">A campaign that forbids added music or sound effects still wins.</span>}
          </div>
        )}

        {tab === "end" && (
          <div className="stack">
            <Pick label="Text at the end" value={c.end.enabled} options={[[true, "Show"], [false, "Hide"]]} onChange={(enabled) => set({ end: enabled === undefined ? {} : enabled ? { ...c.end, enabled, text: c.end.text ?? (end.text || END_TEMPLATES[0]) } : { enabled } })} />
            {c.end.enabled === true && (
              <>
                <input className="input" value={c.end.text ?? end.text} maxLength={160} aria-label="End text" placeholder="e.g. Follow for part 2" onChange={(e) => set({ end: { ...c.end, text: e.target.value } })} />
                <div className="row wrap" style={{ gap: 6 }}>
                  {END_TEMPLATES.map((t) => (
                    <button key={t} type="button" className={`chip-btn ${c.end.text === t ? "on" : ""}`} onClick={() => set({ end: { ...c.end, text: t } })}>
                      {t}
                    </button>
                  ))}
                </div>
                <Slider id="bulk-end-secs" label="Shows for the last" shown={c.end.duration != null ? `${c.end.duration}s` : <span className="muted">left as is</span>} value={end.duration} min={1} max={6} step={0.5} onChange={(duration) => set({ end: { ...c.end, duration } })} />
                <Pick label="Look" value={c.end.look} options={[["overlay", "Over the video"], ["card", "End card"]]} onChange={(v) => set({ end: { ...c.end, look: v } })} />
                <div className="field">
                  <span className="label-text">Style</span>
                  <HookStylePicker value={end.style} onChange={(v) => set({ end: { ...c.end, style: v } })} />
                </div>
              </>
            )}
          </div>
        )}

        {tab === "format" && (
          <div className="stack">
            <div className="field">
              <label htmlFor="bulk-layout">Framing</label>
              <select id="bulk-layout" className="select" value={c.layout ?? ""} onChange={(e) => set({ layout: (e.target.value || undefined) as Layout | undefined })}>
                <option value="">Leave as is</option>
                {LAYOUT_OPTIONS.map((o) => (
                  <option key={o.key} value={o.key}>
                    {o.label}
                  </option>
                ))}
              </select>
              <span className="hint">{LAYOUT_OPTIONS.find((o) => o.key === c.layout)?.desc ?? "To mark where the webcam is, use the Framing button on the video page."}</span>
            </div>
            <Pick label="Shape" value={c.aspect} options={[["9:16", "9:16"], ["1:1", "1:1"], ["16:9", "16:9"]]} onChange={(aspect) => set({ aspect })} />
            <Pick label="Resolution" value={c.height} options={[[720, "720p"], [1080, "1080p"]]} onChange={(height) => set({ height })} />
          </div>
        )}

        <div className="divider" />
        <div className="field">
          <span className="label-text">Will change</span>
          {changes.length ? (
            <div className="chips">
              {changes.map(([label, undo]) => (
                <span className="chip" key={label}>
                  {label}
                  <button aria-label={`Don't change: ${label}`} onClick={() => set(undo)}>
                    ×
                  </button>
                </span>
              ))}
            </div>
          ) : (
            <span className="small muted">Nothing yet. Change a setting above.</span>
          )}
        </div>
        <OnYouTubeNote clips={targets} />
        <label className="check">
          <input type="checkbox" checked={render} onChange={(e) => setRender(e.target.checked)} /> Re-render the clips that already have a video
        </label>
      </div>
    </Modal>
  );
}
