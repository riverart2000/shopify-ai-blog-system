import { useEffect, useRef, useState } from "react";
import { Form, Link, useFetcher } from "react-router";

import type { ActionResult, Product } from "../../lib/social-engine.types";
import { useSocial } from "./context";
import { ProductPicker, type PickedProduct } from "./ProductPicker";
import { Badge, Banner, Card, EmptyState, Field, Hidden, SectionHeader, TimeText } from "./ui";

export type ScriptSegment = { hook: string; body: string[]; close: string };
export type ScriptBody = {
  intro?: string; outro?: string; youtube_title?: string; youtube_description?: string; segments?: ScriptSegment[];
};
export type FounderScript = {
  id: string; status: string; title: string; angle: string; format: string; thoughts: string; style: string;
  model_choice: string; product_ids: string[]; script: ScriptBody; warnings: string[]; error: string; video_id: string;
  minutes: number; created_at: number; updated_at: number;
};
export type FounderNote = { id: string; body: string; created_at: number; updated_at: number };
export type ModelChoice = { id: string; label: string };
export type ScriptsResponse = {
  scripts: FounderScript[];
  ideas: { pending: boolean; error: string };
  model_choices: ModelChoice[];
  styles: ModelChoice[];
  last_model: string;
  settings: ScriptSettings;
};
export type ScriptSettings = {
  script_minutes: number; script_minutes_min: number; script_minutes_max: number; clips_per_video: number;
  ideas_max: number; ideas_default: number; note_max_chars: number; note_autosave_seconds: number;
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

export function LengthField({ settings, value }: { settings: ScriptSettings; value?: number }) {
  return (
    <Field label="Length (minutes)">
      <input name="minutes" type="number" min={settings.script_minutes_min} max={settings.script_minutes_max}
        defaultValue={value || settings.script_minutes} className="sa-input" style={{ maxWidth: 110 }} />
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

export function FounderScriptsSection({ data, notes, products, busy }: {
  data: ScriptsResponse; notes: FounderNote[]; products: Product[]; busy: boolean;
}) {
  const [picked, setPicked] = useState<PickedProduct[]>([]);
  const titles = new Map(products.map((product) => [String(product.product_id), product.title]));
  const { settings } = data;
  return (
    <Card>
      <SectionHeader
        title="Video ideas and scripts"
        description={`Write down what's on your mind and get video ideas, then a script for each in ${settings.clips_per_video} parts, each part a short clip on its own. You choose each script's length.`}
      />
      <Form method="post" className="sa-stack">
        <Hidden values={{ intent: "ideas" }} />
        <NotesEditor notes={notes} settings={settings} />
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
          <LengthField settings={data.settings} value={script.minutes} />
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

/** "Your thoughts" as saved notes: the open note saves itself shortly after typing stops, so long
 * thoughts can be carried on later (from any device). Its text is what "Get ideas" sends. */
function NotesEditor({ notes, settings }: { notes: FounderNote[]; settings: ScriptSettings }) {
  const { tz } = useSocial();
  const saver = useFetcher<ActionResult<{ note: FounderNote }>>();
  const [noteId, setNoteId] = useState(notes[0]?.id || "");
  const [text, setText] = useState(notes[0]?.body || "");
  const [savedText, setSavedText] = useState<string | null>(notes[0]?.body || "");  // what the server has (or is being sent)
  const [failedText, setFailedText] = useState<string | null>(null);              // no automatic retry of the same text
  const openKey = useRef(0);   // bumps when another note is opened, so a late reply can't touch it
  const sentKey = useRef(0);
  const saving = saver.state !== "idle";
  const dirty = text !== savedText;
  const reply = saver.data;

  useEffect(() => {
    if (!reply || sentKey.current !== openKey.current) return;
    if (reply.ok) {
      if (reply.data?.note) setNoteId(reply.data.note.id);
      setFailedText(null);
    } else if (reply.intent === "save_note") {
      setFailedText(savedText);
      setSavedText(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only a new reply matters
  }, [reply]);

  const save = (body: string) => {
    if (!noteId && !body.trim()) return;
    setSavedText(body);
    sentKey.current = openKey.current;
    saver.submit({ intent: "save_note", note_id: noteId, body }, { method: "post" });
  };

  useEffect(() => {
    if (saving || !dirty || text === failedText) return;
    const timer = setTimeout(() => save(text), settings.note_autosave_seconds * 1000);
    return () => clearTimeout(timer);
  });

  const open = (note: FounderNote | null) => {
    openKey.current += 1;
    setNoteId(note?.id || "");
    setText(note?.body || "");
    setSavedText(note?.body || "");
    setFailedText(null);
  };

  const failed = reply && !reply.ok && reply.intent === "save_note" && failedText !== null && !saving ? reply.error || "Not saved." : "";
  const status = saving ? "Saving…" : failed ? "" : dirty ? "Not saved yet" : noteId ? "Saved" : "";
  const firstLine = (body: string) => body.trim().split("\n")[0] || "(empty)";

  return (
    <div className="sa-stack">
      {notes.length ? (
        <Field label="Your saved notes" help="Open one to carry on writing.">
          <div className="sa-row" style={{ flexWrap: "wrap" }}>
            {notes.map((note) => (
              <button key={note.id} type="button" className={`sa-btn${note.id === noteId ? " sa-btn-primary" : ""}`}
                disabled={saving || dirty} onClick={() => open(note)}
                style={{ maxWidth: 260, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                {firstLine(note.body)} <span className="sa-muted">· <TimeText epoch={note.updated_at} tz={tz} relative /></span>
              </button>
            ))}
            <button type="button" className="sa-btn sa-btn-plain" disabled={saving || dirty} onClick={() => open(null)}>New note</button>
          </div>
        </Field>
      ) : null}
      <Field label="Your thoughts" help="A theme, a story, an opinion, what customers keep asking. Saves itself as you type; leave empty for ideas from the products alone.">
        <textarea name="thoughts" rows={8} maxLength={settings.note_max_chars} className="sa-input" value={text}
          onChange={(event) => setText(event.target.value)}
          placeholder="Why I always travel with a toe separator; what people get wrong with massage guns…" />
      </Field>
      <div className="sa-row" style={{ alignItems: "center" }}>
        <span className="sa-muted">{status}{status ? " · " : ""}{text.length.toLocaleString()} / {settings.note_max_chars.toLocaleString()} characters</span>
        {dirty && !saving ? <button type="button" className="sa-btn sa-btn-plain" onClick={() => save(text)}>Save now</button> : null}
        {noteId && !saving ? (
          <button type="button" className="sa-btn sa-btn-plain" onClick={() => {
            if (!window.confirm("Delete this note? This can't be undone.")) return;
            const id = noteId;
            open(null);
            sentKey.current = openKey.current;
            saver.submit({ intent: "delete_note", note_id: id }, { method: "post" });
          }}>Delete note</button>
        ) : null}
      </div>
      {failed ? <Banner tone="critical" title="Your note wasn't saved">{failed} Keep this page open and press Save now.</Banner> : null}
    </div>
  );
}
