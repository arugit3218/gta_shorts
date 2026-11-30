/** The hook title designer: pick a title-line style or a simple look, then change its lines, font, colours,
 * box, size and place. Every preview is drawn by the server, so it matches the finished video. */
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

/** The server's drawing of a title. Text is cut to 160 characters (what the server accepts); if the drawing fails, say so. */
export function HookPreviewImg({ text, design, alt }: { text: string; design: HookDesign; alt: string }) {
  const [failed, setFailed] = useState("");
  const src = media.hookPreview(text.slice(0, 160), design);
  if (failed === src) return <span className="small muted">Preview unavailable right now.</span>;
  return <img src={src} alt={alt} onError={() => setFailed(src)} />;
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
  backdrop,
}: {
  value: HookDesign | null | undefined;
  onChange: (d: HookDesign) => void;
  /** the hook being written, shown large in the live preview */
  sample?: string;
  /** offer going back to the older title styles */
  allowClassic?: boolean;
  /** a picture from the video to show the preview on */
  backdrop?: string;
}) {
  const styles = usePoll(api.hookStyles, []).data;
  const [more, setMore] = useState(false);
  const live = useSettled({ text: sample?.trim() || TILE_TEXT, design: value });
  if (!styles) return <div className="skeleton" style={{ height: 120 }} />;
  const classic = isClassic(value);
  const d = classic ? null : (value as HookDesign);
  const upd = (patch: Partial<HookDesign>) => d && onChange({ ...d, ...patch });
  // a new look keeps where the hook shows; title-line styles stay for the whole clip
  const pick = (next: HookDesign) => onChange({ ...next, y: d?.y ?? null });
  const tile = (p: { key: string; label: string; hint: string; design: HookDesign }) => (
    <button key={p.key} type="button" role="radio" aria-checked={d?.preset === p.key} className={`hd-tile ${d?.preset === p.key ? "on" : ""}`} onClick={() => pick(p.design)} title={p.hint}>
      <span className="hd-stage">
        <img src={media.hookPreview(TILE_TEXT, p.design)} alt="" loading="lazy" />
      </span>
      <span className="small">{p.label}</span>
    </button>
  );
  const titles = styles.presets.filter((p) => p.design.whole_clip);
  const simple = styles.presets.filter((p) => !p.design.whole_clip);
  // line-by-line settings: two controls, one per title line (colours take turns down the lines)
  const two = (list: string[], fallback: string, i: number, v: string) => {
    const next = [list[0] ?? fallback, list[1] ?? list[0] ?? fallback];
    next[i] = v;
    return next;
  };
  const boxed = d && (d.box === "lines" || d.box === "marker");

  return (
    <div className="stack sm">
      <span className="label-text">Title lines</span>
      <div className="hd-grid" role="radiogroup" aria-label="Title line style">
        {titles.map(tile)}
      </div>
      <span className="label-text">Simple looks</span>
      <div className="hd-grid" role="radiogroup" aria-label="Simple hook style">
        {allowClassic && (
          <button
            type="button"
            role="radio"
            aria-checked={classic}
            className={`hd-tile ${classic ? "on" : ""}`}
            onClick={() => onChange({ ...(styles.presets.find((p) => p.key === "classic_white") ?? styles.presets[0]).design, preset: "classic" })}
          >
            <span className="hd-stage hd-plain">Classic</span>
            <span className="small">Plain styles</span>
          </button>
        )}
        {simple.map(tile)}
      </div>
      {d && (
        <>
          {live.design && !isClassic(live.design) && (
            <div className="hd-stage hd-live" style={backdrop ? { backgroundImage: `url(${backdrop})`, backgroundSize: "cover", backgroundPosition: "center" } : undefined}>
              <HookPreviewImg text={live.text} design={live.design} alt="Your hook in this style" />
            </div>
          )}
          <span className="hint small muted">
            {styles.presets.find((p) => p.key === d.preset)?.hint} Put <code>*stars*</code> around a word to highlight it, and <code>|</code> where a new line should start.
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
            {d.line_colors.length ? (
              <>
                <Colour label="Line 1" value={d.line_colors[0]} onChange={(v) => upd({ line_colors: two(d.line_colors, d.color, 0, v) })} />
                <Colour label="Line 2" value={d.line_colors[1] ?? d.line_colors[0]} onChange={(v) => upd({ line_colors: two(d.line_colors, d.color, 1, v) })} />
              </>
            ) : (
              <Colour label="Text" value={d.color} onChange={(color) => upd({ color })} />
            )}
            <Colour label="Highlight" value={d.accent} onChange={(accent) => upd({ accent })} />
            {boxed && d.line_boxes.length ? (
              <>
                <Colour label="Box 1" value={d.line_boxes[0]} onChange={(v) => upd({ line_boxes: two(d.line_boxes, d.box_color, 0, v) })} />
                <Colour label="Box 2" value={d.line_boxes[1] ?? d.line_boxes[0]} onChange={(v) => upd({ line_boxes: two(d.line_boxes, d.box_color, 1, v) })} />
              </>
            ) : (
              d.box !== "none" && <Colour label="Box" value={d.box_color} onChange={(box_color) => upd({ box_color })} />
            )}
            {d.gradient && <Colour label="Fades to" value={d.gradient} onChange={(gradient) => upd({ gradient })} />}
            {d.outline > 0 && <Colour label="Outline" value={d.outline_color} onChange={(outline_color) => upd({ outline_color })} />}
          </div>
          <div className="row wrap" style={{ gap: 14 }}>
            <label className="check small">
              <input type="checkbox" checked={d.line_colors.length > 0} onChange={(e) => upd({ line_colors: e.target.checked ? [d.color, "#FFE100"] : [] })} />{" "}
              <span>Different colour per line</span>
            </label>
            {boxed && (
              <label className="check small">
                <input type="checkbox" checked={d.line_boxes.length > 0} onChange={(e) => upd({ line_boxes: e.target.checked ? [d.box_color, "#E5242B"] : [] })} />{" "}
                <span>Different box per line</span>
              </label>
            )}
            <label className="check small">
              <input type="checkbox" checked={d.number_pop} onChange={(e) => upd({ number_pop: e.target.checked })} /> <span>Make numbers and prices big</span>
            </label>
          </div>
          <div className="grid cols-2">
            <div className="field">
              <label htmlFor="hd-kicker">Small tag above (optional)</label>
              <input id="hd-kicker" className="input" value={d.kicker} maxLength={40} placeholder="e.g. WAIT FOR IT" onChange={(e) => upd({ kicker: e.target.value })} />
            </div>
            <div className="field">
              <span className="label-text">Alignment</span>
              <div className="seg">
                <button type="button" className={d.align === "center" ? "active" : ""} onClick={() => upd({ align: "center" })}>
                  Centre
                </button>
                <button type="button" className={d.align === "left" ? "active" : ""} onClick={() => upd({ align: "left" })}>
                  Left
                </button>
              </div>
            </div>
            {[0, 1].map((i) => (
              <div className="field" key={i}>
                <label htmlFor={`hd-scale-${i}`}>
                  {i ? "Next lines" : "First line"} size {Math.round((d.line_scale[i] ?? d.line_scale[0] ?? 1) * 100)}%
                </label>
                <input
                  id={`hd-scale-${i}`}
                  type="range"
                  min={0.5}
                  max={1.8}
                  step={0.05}
                  value={d.line_scale[i] ?? d.line_scale[0] ?? 1}
                  onChange={(e) => {
                    const next = [d.line_scale[0] ?? 1, d.line_scale[1] ?? d.line_scale[0] ?? 1];
                    next[i] = +e.target.value;
                    upd({ line_scale: next });
                  }}
                />
              </div>
            ))}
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
                  ["marker", "Marker"],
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
                  <span className="label-text">Letter effect</span>
                  <div className="seg">
                    {(
                      [
                        ["none", "None"],
                        ["glow", "Glow"],
                        ["block", "3D edge"],
                      ] as const
                    ).map(([k, l]) => (
                      <button key={k} type="button" className={d.effect === k ? "active" : ""} onClick={() => upd({ effect: k })}>
                        {l}
                      </button>
                    ))}
                  </div>
                  <span className="hint">Glow and 3D use the highlight colour.</span>
                </div>
                <div className="field">
                  <label htmlFor="hd-tilt">Tilt {d.tilt}°</label>
                  <input id="hd-tilt" type="range" min={-8} max={8} step={0.5} value={d.tilt} onChange={(e) => upd({ tilt: +e.target.value })} />
                </div>
                <label className="check small">
                  <input type="checkbox" checked={!!d.gradient} onChange={(e) => upd({ gradient: e.target.checked ? "#FF6A00" : null })} /> <span>Colour fade in the letters</span>
                </label>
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
