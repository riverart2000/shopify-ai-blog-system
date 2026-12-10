import { useEffect, useState } from "react";
import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { Form, Link, redirect, useActionData, useLoaderData } from "react-router";

import {
  LengthField, ModelSelect, SCRIPT_STATUS, StyleSelect, type FounderScript, type ScriptBody, type ScriptsResponse,
} from "../components/social/FounderScripts";
import { ActionBanner, Badge, Banner, Card, Field, Hidden, LoadError, usePolling, useBusy } from "../components/social/ui";
import { SocialEngineError, errorMessage, formString, runIntent, safeId, seFetch, seg } from "../lib/social-engine.server";
import { authenticate } from "../shopify.server";

export const handle = { title: "Video script" };

export const loader = async ({ request, params }: LoaderFunctionArgs) => {
  await authenticate.admin(request);
  try {
    const scriptId = safeId(params.scriptId);
    const [detail, list] = await Promise.all([
      seFetch<{ script: FounderScript }>(`/founder-scripts/${seg(scriptId)}`),
      seFetch<ScriptsResponse>("/founder-scripts"),
    ]);
    return { script: detail.script, model_choices: list.model_choices, styles: list.styles, settings: list.settings, error: "" };
  } catch (error) {
    return { script: null, model_choices: [], styles: [], settings: null, error: errorMessage(error) };
  }
};

/** The edit form posts one field per line of the script; rebuild the script from them. */
function scriptFromForm(form: FormData): ScriptBody {
  const count = Number(formString(form, "segment_count")) || 0;
  const segments = Array.from({ length: count }, (_, i) => ({
    hook: formString(form, `hook_${i}`),
    body: formString(form, `body_${i}`).split("\n").map((line) => line.trim()).filter(Boolean),
    close: formString(form, `close_${i}`),
  }));
  if (segments.some((segment) => !segment.hook || !segment.close)) {
    throw new SocialEngineError("Every part needs its hook and its close.");
  }
  return {
    intro: formString(form, "intro"), outro: formString(form, "outro"), segments,
    youtube_title: formString(form, "youtube_title"), youtube_description: formString(form, "youtube_description"),
  };
}

export const action = async ({ request, params }: ActionFunctionArgs) => {
  await authenticate.admin(request);
  const form = await request.formData();
  const intent = String(form.get("intent") || "");
  const path = `/founder-scripts/${seg(safeId(params.scriptId))}`;
  if (intent === "delete_script") {
    await seFetch(`${path}/delete`, { method: "POST" });
    return redirect("/app/social/founder-videos");
  }
  return runIntent(intent, async () => {
    switch (intent) {
      case "write": {
        await seFetch(`${path}/write`, {
          body: {
            style: formString(form, "style"), model: formString(form, "model"), notes: formString(form, "notes"),
            minutes: Number(formString(form, "minutes")) || 0,
          },
        });
        return { message: "Rewriting the script with your notes. This page updates by itself when it's ready." };
      }
      case "edit": {
        await seFetch(`${path}/edit`, { body: { title: formString(form, "title"), script: scriptFromForm(form) } });
        return { message: "Saved." };
      }
      default:
        throw new SocialEngineError(`Unknown action "${intent}".`);
    }
  });
};

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button type="button" className="sa-btn" disabled={!text}
      onClick={() => navigator.clipboard.writeText(text).then(() => setCopied(true), () => setCopied(false))}>
      {copied ? "Copied" : label}
    </button>
  );
}

export default function FounderScriptPage() {
  const { script, model_choices: modelChoices, styles, settings, error } = useLoaderData<typeof loader>();
  const result = useActionData<typeof action>();
  const { busy } = useBusy();
  const [editing, setEditing] = useState(false);
  usePolling(script?.status === "writing", 5_000);
  useEffect(() => {
    if (result && "intent" in result && result.intent === "edit" && result.ok) setEditing(false);
  }, [result]);

  if (error || !script) return <LoadError error={error || "Script not found."} />;
  const body = script.script || {};
  const segments = body.segments || [];
  const status = SCRIPT_STATUS[script.status] || { label: script.status, tone: "neutral" as const };
  const written = segments.length > 0;

  return (
    <div className="sa-stack">
      <ActionBanner result={result} />
      <div className="sa-row sa-no-print" style={{ justifyContent: "space-between" }}>
        <Link to="/app/social/founder-videos">← Founder videos</Link>
        <div className="sa-row">
          <Badge tone={status.tone}>{status.label}</Badge>
          {written ? <button type="button" className="sa-btn" onClick={() => window.print()}>Print</button> : null}
          {written ? <button type="button" className="sa-btn" disabled={script.status === "writing"} onClick={() => setEditing(!editing)}>{editing ? "Stop editing" : "Edit"}</button> : null}
        </div>
      </div>
      {script.status === "writing" ? <Banner tone="info">Writing the script. This page updates by itself.</Banner> : null}
      {script.status === "failed" && script.error ? <Banner tone="critical" title="Writing failed">{script.error}</Banner> : null}
      {script.warnings.length ? (
        <div className="sa-no-print">
          <Banner tone="warning" title="Check these lines before you record">
            <ul>{script.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>
          </Banner>
        </div>
      ) : null}

      {editing && written ? (
        <EditForm script={script} busy={busy} />
      ) : (
        <Card className="sa-read">
          <h1>{script.title}</h1>
          {script.angle ? <p className="sa-muted">{script.angle}</p> : null}
          {written ? (
            <>
              {body.intro ? <section><h2>Intro</h2><p><strong>{body.intro}</strong></p></section> : null}
              {segments.map((segment, i) => (
                <section key={i} className="sa-read-part">
                  <h2>Part {i + 1}</h2>
                  <p><strong>{segment.hook}</strong></p>
                  <ul>{segment.body.map((line, j) => <li key={j}>{line}</li>)}</ul>
                  <p><strong>{segment.close}</strong></p>
                </section>
              ))}
              {body.outro ? <section><h2>Outro</h2><p><strong>{body.outro}</strong></p></section> : null}
            </>
          ) : (
            <p className="sa-muted">No script yet. Choose a style and model below and write it.</p>
          )}
        </Card>
      )}

      {written ? (
        <Card className="sa-no-print">
          <h3 style={{ marginTop: 0 }}>For YouTube</h3>
          <p><strong>Title:</strong> {body.youtube_title}</p>
          <p style={{ whiteSpace: "pre-wrap" }}><strong>Description:</strong> {body.youtube_description}</p>
          <div className="sa-row">
            <CopyButton text={body.youtube_title || ""} label="Copy title" />
            <CopyButton text={body.youtube_description || ""} label="Copy description" />
          </div>
        </Card>
      ) : null}

      <Card className="sa-no-print">
        <h3 style={{ marginTop: 0 }}>{written ? "Rewrite with my notes" : "Write this script"}</h3>
        {script.thoughts ? <p className="sa-muted" style={{ whiteSpace: "pre-wrap" }}>Your thoughts so far: {script.thoughts}</p> : null}
        <Form method="post" className="sa-stack">
          <Hidden values={{ intent: "write" }} />
          <Field label={written ? "What to change" : "Anything to add (optional)"} help="Your own story, a point to add, what to cut. It's added to your thoughts for this script.">
            <textarea name="notes" rows={4} maxLength={settings?.note_max_chars} className="sa-input" required={written} />
          </Field>
          <div className="sa-grid sa-grid-2">
            <StyleSelect styles={styles} value={script.style} />
            <ModelSelect choices={modelChoices} value={script.model_choice} />
            {settings ? <LengthField settings={settings} value={script.minutes} /> : null}
          </div>
          <div className="sa-row">
            <button type="submit" className="sa-btn sa-btn-primary" disabled={busy || script.status === "writing"}>{written ? "Rewrite" : "Write script"}</button>
          </div>
        </Form>
        <Form method="post" style={{ marginTop: 12 }}>
          <Hidden values={{ intent: "delete_script" }} />
          <button type="submit" className="sa-btn sa-btn-plain" disabled={busy || script.status === "writing"}>Delete this script</button>
        </Form>
      </Card>
    </div>
  );
}

function EditForm({ script, busy }: { script: FounderScript; busy: boolean }) {
  const body = script.script || {};
  const segments = body.segments || [];
  return (
    <Card>
      <Form method="post" className="sa-stack">
        <Hidden values={{ intent: "edit", segment_count: segments.length }} />
        <Field label="Title"><input name="title" defaultValue={script.title} required maxLength={200} className="sa-input" /></Field>
        <Field label="Intro (word for word)"><textarea name="intro" defaultValue={body.intro} rows={2} className="sa-input" /></Field>
        {segments.map((segment, i) => (
          <Card muted key={i}>
            <h3 style={{ marginTop: 0 }}>Part {i + 1}</h3>
            <Field label="Hook"><textarea name={`hook_${i}`} defaultValue={segment.hook} rows={2} required className="sa-input" /></Field>
            <Field label="Talking points" help="One per line.">
              <textarea name={`body_${i}`} defaultValue={segment.body.join("\n")} rows={Math.max(3, segment.body.length + 1)} className="sa-input" />
            </Field>
            <Field label="Close"><textarea name={`close_${i}`} defaultValue={segment.close} rows={2} required className="sa-input" /></Field>
          </Card>
        ))}
        <Field label="Outro (word for word)"><textarea name="outro" defaultValue={body.outro} rows={2} className="sa-input" /></Field>
        <Field label="YouTube title"><input name="youtube_title" defaultValue={body.youtube_title} className="sa-input" /></Field>
        <Field label="YouTube description"><textarea name="youtube_description" defaultValue={body.youtube_description} rows={4} className="sa-input" /></Field>
        <div className="sa-row"><button type="submit" className="sa-btn sa-btn-primary" disabled={busy}>Save</button></div>
      </Form>
    </Card>
  );
}
