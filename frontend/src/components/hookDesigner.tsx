/** The hook title designer: pick a look, then change its font, colours, box, size and place.
 * Every preview is drawn by the server, so it matches the finished video. */
import { useEffect, useState } from "react";
import { api, media } from "../api";
import { usePoll } from "../hooks";
import type { HookDesign } from "../types";

const TILE_TEXT = "Wait for the *end* 😳";
const SIZES = { min: 0.022, max: 0.056 };

export const isClassic = (d: HookDesign | null | undefined) => !d || d.preset === "classic";

function useSettled<T>(value: T, ms = 300): T {
  const [v, setV] = useState(value);
  const key = JSON.stringify(value);
  useEffect(() => {
    const t = window.setTimeout(() => setV(value), ms);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, ms]);
  return v;
}

function Colour({ label, value, onChange }: { label: string; value: string; onChange: (v: string) => void }) {
  return (
    <label className="hd-colour">
      <input type="color" value={value} onChange={(e) => onChange(e.target.value.toUpperCase())} />
      <span className="small">{label}</span>
    </label>
  );
}

export function HookDesigner({
  value,
  onChange,
  sample,
  allowClassic = false,
}: {
  value: HookDesign | null | undefined;
  onChange: (d: HookDesign) => void;
  /** the hook being written, shown large in the live preview */
  sample?: string;
  /** offer going back to the older title styles */
  allowClassic?: boolean;
}) {
  const styles = usePoll(api.hookStyles, []).data;
  const [more, setMore] = useState(false);
  const live = useSettled({ text: sample?.trim() || TILE_TEXT, design: value });
  if (!styles) return <div className="skeleton" style={{ height: 120 }} />;
  const classic = isClassic(value);
  const d = classic ? null : (value as HookDesign);
  const upd = (patch: Partial<HookDesign>) => d && onChange({ ...d, ...patch });
  // a new look keeps where and how long the hook shows
  const pick = (next: HookDesign) => onChange({ ...next, y: d?.y ?? null, whole_clip: d?.whole_clip ?? false });

  return (
    <div className="stack sm">
      <div className="hd-grid" role="radiogroup" aria-label="Hook style">
        {allowClassic && (
          <button type="button" role="radio" aria-checked={classic} className={`hd-tile ${classic ? "on" : ""}`} onClick={() => onChange({ ...styles.presets[0].design, preset: "classic" })}>
            <span className="hd-stage hd-plain">Classic</span>
            <span className="small">Simple styles</span>
          </button>
        )}
        {styles.presets.map((p) => (
          <button key={p.key} type="button" role="radio" aria-checked={d?.preset === p.key} className={`hd-tile ${d?.preset === p.key ? "on" : ""}`} onClick={() => pick(p.design)} title={p.hint}>
            <span className="hd-stage">
              <img src={media.hookPreview(TILE_TEXT, p.design)} alt="" loading="lazy" />
            </span>
            <span className="small">{p.label}</span>
          </button>
        ))}
      </div>
      {d && (
        <>
          {live.design && !isClassic(live.design) && (
            <div className="hd-stage hd-live">
              <img src={media.hookPreview(live.text, live.design)} alt="Your hook in this style" />
            </div>
          )}
          <span className="hint small muted">
            {styles.presets.find((p) => p.key === d.preset)?.hint} Put <code>*stars*</code> around a word to highlight it.
          </span>
          <div className="grid cols-2">
            <div className="field">
              <label htmlFor="hd-font">Font</label>
              <select id="hd-font" className="select" value={d.font} onChange={(e) => upd({ font: e.target.value })}>
                {styles.fonts.map((f) => (
                  <option key={f.key} value={f.key}>
                    {f.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="hd-size">Text size</label>
              <input id="hd-size" type="range" min={SIZES.min} max={SIZES.max} step={0.001} value={d.size} onChange={(e) => upd({ size: +e.target.value })} />
            </div>
          </div>
          <div className="row wrap" style={{ gap: 14 }}>
            <Colour label="Text" value={d.color} onChange={(color) => upd({ color })} />
            <Colour label="Highlight" value={d.accent} onChange={(accent) => upd({ accent })} />
            {d.box !== "none" && <Colour label="Box" value={d.box_color} onChange={(box_color) => upd({ box_color })} />}
            {d.outline > 0 && <Colour label="Outline" value={d.outline_color} onChange={(outline_color) => upd({ outline_color })} />}
          </div>
          <div className="field">
            <span className="label-text">Box behind the text</span>
            <div className="seg">
              {(
                [
                  ["none", "None"],
                  ["lines", "Each line"],
                  ["card", "One card"],
                  ["bar", "Full-width bar"],
                ] as const
              ).map(([k, l]) => (
                <button key={k} type="button" className={d.box === k ? "active" : ""} onClick={() => upd({ box: k })}>
                  {l}
                </button>
              ))}
            </div>
          </div>
          <div className="grid cols-2">
            <div className="field">
              <span className="label-text">Position</span>
              <div className="seg">
                <button type="button" className={d.y == null ? "active" : ""} onClick={() => upd({ y: null })} title="Near the top, clear of the logo and captions">
                  Automatic
                </button>
                <button type="button" className={d.y != null ? "active" : ""} onClick={() => upd({ y: d.y ?? 0.3 })}>
                  Choose
                </button>
              </div>
              {d.y != null && (
                <>
                  <input type="range" min={0.08} max={0.85} step={0.01} value={d.y} aria-label="Hook height" onChange={(e) => upd({ y: +e.target.value })} />
                  <span className="hint">{Math.round(d.y * 100)}% from the top</span>
                </>
              )}
            </div>
            <div className="field">
              <span className="label-text">Stays on screen</span>
              <div className="seg">
                <button type="button" className={!d.whole_clip ? "active" : ""} onClick={() => upd({ whole_clip: false })}>
                  First seconds
                </button>
                <button type="button" className={d.whole_clip ? "active" : ""} onClick={() => upd({ whole_clip: true })}>
                  Whole clip
                </button>
              </div>
            </div>
          </div>
          <button type="button" className="link-btn small" style={{ alignSelf: "flex-start" }} onClick={() => setMore((m) => !m)}>
            {more ? "Fewer options" : "More options"}
          </button>
          {more && (
            <div className="stack sm">
              <div className="row wrap" style={{ gap: 14 }}>
                <label className="check small">
                  <input type="checkbox" checked={d.uppercase} onChange={(e) => upd({ uppercase: e.target.checked })} /> <span>All capitals</span>
                </label>
                <label className="check small">
                  <input type="checkbox" checked={d.shadow} onChange={(e) => upd({ shadow: e.target.checked })} /> <span>Soft shadow</span>
                </label>
                <label className="check small">
                  <input type="checkbox" checked={d.accent_box} onChange={(e) => upd({ accent_box: e.target.checked })} /> <span>Block behind highlighted words</span>
                </label>
              </div>
              <div className="grid cols-2">
                <div className="field">
                  <label htmlFor="hd-outline">Outline thickness</label>
                  <input id="hd-outline" type="range" min={0} max={0.2} step={0.01} value={d.outline} onChange={(e) => upd({ outline: +e.target.value })} />
                </div>
                {d.box !== "none" && (
                  <div className="field">
                    <label htmlFor="hd-opacity">Box strength</label>
                    <input id="hd-opacity" type="range" min={0.2} max={1} step={0.02} value={d.box_opacity} onChange={(e) => upd({ box_opacity: +e.target.value })} />
                  </div>
                )}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
