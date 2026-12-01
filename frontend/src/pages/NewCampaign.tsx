import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, media } from "../api";
import { HelpTip } from "../components/help";
import { Icon, type IconName } from "../components/Icon";
import { Alert, Spinner, useDialogs, useToast } from "../components/ui";
import type { CampaignType, LogoTemplate } from "../types";
import { byHand } from "../types";

export const TYPE_CARDS: { key: CampaignType; label: string; icon: IconName; desc: string; bullets: string[] }[] = [
  { key: "clipping", label: "Clips", icon: "scissors", desc: "Cut the best moments from long videos (streams, podcasts, gameplay).", bullets: ["Captions + title at the start", "Finds highlights for you"] },
  { key: "logo", label: "Logo", icon: "image", desc: "Clips with the brand's logo on screen the whole time.", bullets: ["You choose each clip; captions + title are added", "Logo placed where the brand wants it"] },
  { key: "music", label: "Music", icon: "music", desc: "Short edits cut to a song's beat, for promoting a track.", bullets: ["Beat-synced montage", "No captions, the song stays loud"] },
];

/**
 * Create a campaign in one step: type + pasted brief → the campaign page. What was read from the brief is
 * shown there (Overview), next to the settings it filled, so it can be checked and fixed in one place.
 */
export default function NewCampaign() {
  const nav = useNavigate();
  const toast = useToast();
  const { confirm } = useDialogs();
  const [type, setType] = useState<CampaignType>("clipping");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [templates, setTemplates] = useState<LogoTemplate[]>([]);
  const [picked, setPicked] = useState<string>(""); // "" = start from scratch
  useEffect(() => {
    api.logoTemplates().then(
      (list) => {
        setTemplates(list);
        // stays on "Start from scratch"; pick a template on purpose
      },
      (e: Error) => setError(e.message),
    );
  }, []);
  const template = type === "logo" ? templates.find((t) => t.id === picked) : undefined;
  const remove = async (t: LogoTemplate) => {
    if (!(await confirm({ title: `Delete the template “${t.name}”?`, body: "Campaigns made from it keep their settings.", confirm: "Delete template", danger: true }))) return;
    try {
      await api.deleteLogoTemplate(t.id);
      setTemplates((list) => list.filter((x) => x.id !== t.id));
      if (picked === t.id) setPicked("");
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const create = async (withBrief: boolean) => {
    setBusy(true);
    setError(null);
    try {
      const label = TYPE_CARDS.find((x) => x.key === type)?.label ?? "New";
      const c = await api.createCampaign(
        template
          ? { template: template.id, text: withBrief ? text.trim() : undefined }
          : { type, text: withBrief ? text.trim() : undefined, name: withBrief ? undefined : `${label} campaign` },
      );
      toast(template ? "Campaign created from your template" : withBrief ? "Campaign created from the brief. Check what was read." : "Campaign created");
      nav(`/campaigns/${c.id}${withBrief || template ? "" : "?tab=requirements"}`);
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  return (
    <div className="stack lg" style={{ maxWidth: 940 }}>
      <div className="page-head">
        <div>
          <h1>New campaign</h1>
          <p className="sub">Pick the type and paste the brief. Everything can be changed afterwards on the campaign page.</p>
        </div>
      </div>
      <div className="stack">
        <h2 className="step-title">
          1. What kind of campaign is it? <HelpTip topic="campaign_type" />
        </h2>
        <div className="type-cards" role="radiogroup" aria-label="Campaign type">
          {TYPE_CARDS.map((t) => (
            <button key={t.key} type="button" role="radio" aria-checked={type === t.key} className={`type-card ${type === t.key ? "on" : ""}`} onClick={() => setType(t.key)}>
              <span className="ico">
                <Icon name={t.icon} size={20} />
              </span>
              <strong className="tc-title">{t.label}</strong>
              <span className="small muted">{t.desc}</span>
              <ul>
                {t.bullets.map((b) => (
                  <li key={b}>{b}</li>
                ))}
              </ul>
            </button>
          ))}
        </div>
        <span className="small muted">UGC (your own on-camera videos) comes later.</span>
      </div>
      {type === "logo" && templates.length > 0 && (
        <div className="stack">
          <h2 className="step-title">Your logo templates</h2>
          <div className="type-cards" role="radiogroup" aria-label="Logo template">
            {templates.map((t) => (
              <div key={t.id} className="stack">
                <button type="button" role="radio" aria-checked={picked === t.id} className={`type-card ${picked === t.id ? "on" : ""}`} onClick={() => setPicked(t.id)}>
                  <img src={media.logoTemplate(t.id, t.updated_at)} alt="" style={{ width: "100%", height: 64, objectFit: "contain" }} />
                  <strong className="tc-title">{t.name}</strong>
                  <span className="small muted">
                    {byHand(t.brief) ? "you choose the clips" : "clips found for you"} · {t.brief.min_duration || t.brief.max_duration ? `${t.brief.min_duration ?? "any"}–${t.brief.max_duration ?? "any"} s` : "any length"} · {t.brief.captions ? "captions on" : "no captions"}
                  </span>
                </button>
                <button type="button" className="link-btn small" onClick={() => remove(t)}>
                  Delete template
                </button>
              </div>
            ))}
            <button type="button" role="radio" aria-checked={!picked} className={`type-card ${picked ? "" : "on"}`} onClick={() => setPicked("")}>
              <strong className="tc-title">Start from scratch</strong>
              <span className="small muted">Upload a logo and set everything up.</span>
            </button>
          </div>
        </div>
      )}
      <div className="stack">
        <h2 className="step-title">2. Paste the brief{template ? " (optional)" : ""}</h2>
        <textarea
          className="textarea"
          rows={9}
          value={text}
          onChange={(e) => setText(e.target.value)}
          aria-label="Campaign brief"
          placeholder={"Copy everything from the campaign page: pay, length, logo and sound rules, what to put in the caption, do's and don'ts…"}
        />
        <span className="small muted">Read on this Mac with simple rules; nothing is sent anywhere. On the next page you'll see exactly what was read, with the line it came from, so you can check it.</span>
      </div>
      {error && <Alert kind="danger">{error}</Alert>}
      <div className="row between">
        {template ? (
          <span className="small muted">Uses the logo and settings saved in “{template.name}”.</span>
        ) : (
          <button className="link-btn" onClick={() => create(false)} disabled={busy}>
            No brief? Create an empty campaign and fill it in yourself
          </button>
        )}
        <button className="btn primary lg" onClick={() => create(!!text.trim())} disabled={busy || (!template && !text.trim())}>
          {busy ? <Spinner /> : <Icon name="sparkles" />} {template ? "Create campaign" : "Create campaign from the brief"}
        </button>
      </div>
    </div>
  );
}
