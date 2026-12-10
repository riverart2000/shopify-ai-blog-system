import { useState } from "react";
import { Form, Link } from "react-router";

import type { Product } from "../../lib/social-engine.types";
import { ProductPicker, type PickedProduct } from "./ProductPicker";
import { Badge, Banner, Card, EmptyState, Field, Hidden, SectionHeader } from "./ui";

export type ScriptSegment = { hook: string; body: string[]; close: string };
export type ScriptBody = {
  intro?: string; outro?: string; youtube_title?: string; youtube_description?: string; segments?: ScriptSegment[];
};
export type FounderScript = {
  id: string; status: string; title: string; angle: string; format: string; thoughts: string; style: string;
  model_choice: string; product_ids: string[]; script: ScriptBody; warnings: string[]; error: string; video_id: string;
  created_at: number; updated_at: number;
};
export type ModelChoice = { id: string; label: string };
export type ScriptsResponse = {
  scripts: FounderScript[];
  ideas: { pending: boolean; error: string };
  model_choices: ModelChoice[];
  styles: ModelChoice[];
  last_model: string;
  settings: { script_minutes: number; clips_per_video: number; ideas_max: number; ideas_default: number };
};

export const SCRIPT_STATUS: Record<string, { label: string; tone: "neutral" | "info" | "success" | "critical" }> = {
  idea: { label: "Idea", tone: "neutral" },
  writing: { label: "Writing…", tone: "info" },
  scripted: { label: "Script ready", tone: "success" },
  recorded: { label: "Recorded", tone: "success" },
  failed: { label: "Needs attention", tone: "critical" },
};

export function scriptsBusy(data: ScriptsResponse | null): boolean {
  return Boolean(data && (data.ideas.pending || data.scripts.some((script) => script.status === "writing")));
}

export function ModelSelect({ choices, value, name = "model" }: { choices: ModelChoice[]; value: string; name?: string }) {
  return (
    <Field label="Model">
      <select name={name} className="sa-input" defaultValue={choices.some((c) => c.id === value) ? value : choices[0]?.id}>
        {choices.map((choice) => <option key={choice.id} value={choice.id}>{choice.label}</option>)}
      </select>
    </Field>
  );
}

export function StyleSelect({ styles, value }: { styles: ModelChoice[]; value?: string }) {
  return (
    <Field label="Style">
      <select name="style" className="sa-input" defaultValue={value || styles[0]?.id}>
        {styles.map((style) => <option key={style.id} value={style.id}>{style.label}</option>)}
      </select>
    </Field>
  );
}

/** Scripts ready to be linked to a video: written, not yet recorded. */
export function ScriptSelect({ scripts, label = "Recorded from script (optional)" }: { scripts: FounderScript[]; label?: string }) {
  const ready = scripts.filter((script) => script.status === "scripted");
  if (!ready.length) return null;
  return (
    <Field label={label} help="Its title, products and topics carry into the posts.">
      <select name="script_id" className="sa-input" defaultValue="">
        <option value="">None</option>
        {ready.map((script) => <option key={script.id} value={script.id}>{script.title}</option>)}
      </select>
    </Field>
  );
}

export function FounderScriptsSection({ data, products, busy }: { data: ScriptsResponse; products: Product[]; busy: boolean }) {
  const [picked, setPicked] = useState<PickedProduct[]>([]);
  const titles = new Map(products.map((product) => [String(product.product_id), product.title]));
  const { settings } = data;
  return (
    <Card>
      <SectionHeader
        title="Video ideas and scripts"
        description={`Write down what's on your mind and get video ideas, then a script for each: about ${settings.script_minutes} minutes in ${settings.clips_per_video} parts, each part a short clip on its own.`}
      />
      <Form method="post" className="sa-stack">
        <Hidden values={{ intent: "ideas" }} />
        <Field label="Your thoughts" help="A theme, a story, an opinion, what customers keep asking. Leave empty for ideas from the products alone.">
          <textarea name="thoughts" rows={4} maxLength={4000} className="sa-input" placeholder="Why I always travel with a toe separator; what people get wrong with massage guns…" />
        </Field>
        <Field label="Products to build ideas around (optional)">
          <ProductPicker selected={picked} onChange={setPicked} name="product_ids" emptyText="None picked: ideas can use any product sold in every market the posts reach." />
        </Field>
        <div className="sa-grid sa-grid-2">
          <ModelSelect choices={data.model_choices} value={data.last_model} />
          <Field label="How many ideas">
            <input name="count" type="number" min={1} max={settings.ideas_max} defaultValue={settings.ideas_default} className="sa-input" />
          </Field>
        </div>
        <div className="sa-row">
          <button type="submit" className="sa-btn sa-btn-primary" disabled={busy || data.ideas.pending}>Get ideas</button>
        </div>
      </Form>
      {data.ideas.pending ? <Banner tone="info">Coming up with ideas. They appear below in a minute or two.</Banner> : null}
      {data.ideas.error ? <Banner tone="critical" title="The last ideas request failed">{data.ideas.error}</Banner> : null}

      {data.scripts.length === 0 ? (
        <EmptyState title="No ideas yet">Write a few thoughts above and press Get ideas.</EmptyState>
      ) : (
        <div className="sa-stack">
          {data.scripts.map((script) => (
            <ScriptCard key={script.id} script={script} data={data} titles={titles} busy={busy} />
          ))}
        </div>
      )}
    </Card>
  );
}

function ScriptCard({ script, data, titles, busy }: {
  script: FounderScript; data: ScriptsResponse; titles: Map<string, string>; busy: boolean;
}) {
  const status = SCRIPT_STATUS[script.status] || { label: script.status, tone: "neutral" as const };
  const canWrite = script.status === "idea" || script.status === "failed";
  return (
    <Card muted accent={status.tone === "critical" ? "critical" : undefined}>
      <div className="sa-row" style={{ justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <h3 style={{ margin: 0 }}>{script.title || "Untitled"}</h3>
          <p className="sa-muted" style={{ margin: "4px 0" }}>{[script.format, script.angle].filter(Boolean).join(" · ")}</p>
          {script.product_ids.length ? (
            <p className="sa-muted" style={{ margin: 0 }}>Products: {script.product_ids.map((id) => titles.get(id) || id).join(", ")}</p>
          ) : null}
        </div>
        <div className="sa-row">
          {script.warnings.length ? <Badge tone="warning">{script.warnings.length} wording {script.warnings.length === 1 ? "warning" : "warnings"}</Badge> : null}
          <Badge tone={status.tone}>{status.label}</Badge>
        </div>
      </div>
      {script.status === "failed" && script.error ? <Banner tone="critical">{script.error}</Banner> : null}
      {canWrite ? (
        <Form method="post" className="sa-row" style={{ alignItems: "flex-end" }}>
          <Hidden values={{ intent: "write", script_id: script.id }} />
          <StyleSelect styles={data.styles} value={script.style} />
          <ModelSelect choices={data.model_choices} value={script.model_choice} />
          <button type="submit" className="sa-btn sa-btn-primary" disabled={busy}>Write script</button>
        </Form>
      ) : null}
      <div className="sa-row">
        <Link className="sa-btn" to={`/app/social/founder-scripts/${script.id}`}>Open</Link>
        <Form method="post"><Hidden values={{ intent: "delete_script", script_id: script.id }} /><button type="submit" className="sa-btn sa-btn-plain" disabled={busy || script.status === "writing"}>Delete</button></Form>
      </div>
    </Card>
  );
}
