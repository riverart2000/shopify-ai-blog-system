import { useEffect, useState } from "react";
import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { Form, Link, redirect, useActionData, useLoaderData } from "react-router";

import { ModelSelect } from "../components/social/FounderScripts";
import { BOOK_STATUS, BookCover, bookBusy, type BookChapter, type BooksLists, type FreeBook } from "../components/social/FreeBooks";
import { ActionBanner, Badge, Banner, Card, Field, Hidden, LoadError, SectionHeader, useBusy, usePolling } from "../components/social/ui";
import { withBookLinks } from "../lib/free-books.server";
import { SocialEngineError, errorMessage, formString, runIntent, safeId, seFetch, seg } from "../lib/social-engine.server";
import { authenticate } from "../shopify.server";

export const handle = { title: "Free book" };

/** Covers, PDFs and Shopify uploads take a while; the app's default 30 s is too short. */
const SLOW_MS = 300_000;

export const loader = async ({ request, params }: LoaderFunctionArgs) => {
  await authenticate.admin(request);
  try {
    const data = await seFetch<BooksLists & { book: FreeBook }>(`/free-books/${seg(safeId(params.bookId))}`);
    return { ...data, book: withBookLinks(data.book), error: "" };
  } catch (error) {
    return { book: null, model_choices: [], image_models: [], notes: [], scripts: [], settings: null, error: errorMessage(error) };
  }
};

function editFromForm(form: FormData) {
  const count = Number(formString(form, "outline_count")) || 0;
  const outline = Array.from({ length: count }, (_, i) => ({
    title: formString(form, `outline_title_${i}`), summary: formString(form, `outline_summary_${i}`),
  }));
  if (outline.some((item) => !item.title)) throw new SocialEngineError("Every chapter needs a title.");
  const chapters = outline.map((item, i) => ({ title: item.title, body: formString(form, `chapter_body_${i}`) }));
  return {
    title: formString(form, "title"), subtitle: formString(form, "subtitle"), blurb: formString(form, "blurb"),
    outline, chapters: chapters.some((chapter) => chapter.body) ? chapters : [],
  };
}

export const action = async ({ request, params }: ActionFunctionArgs) => {
  await authenticate.admin(request);
  const form = await request.formData();
  const intent = String(form.get("intent") || "");
  const base = `/free-books/${seg(safeId(params.bookId))}`;
  return runIntent(intent, async () => {
    switch (intent) {
      case "plan":
        await seFetch(`${base}/plan`, { body: { model: formString(form, "model") } });
        return { message: "Planning the book. This page updates by itself." };
      case "write":
        await seFetch(`${base}/write`, { body: { model: formString(form, "model") } });
        return { message: "Writing the chapters, one at a time. This page updates by itself." };
      case "rewrite": {
        const index = Number(formString(form, "index"));
        await seFetch(`${base}/chapters/${index}/rewrite`, { body: { notes: formString(form, "notes") } });
        return { message: `Rewriting chapter ${index + 1}.` };
      }
      case "edit":
        await seFetch(`${base}/edit`, { body: editFromForm(form) });
        return { message: "Saved." };
      case "cover":
        await seFetch(`${base}/cover`, { body: { prompt: formString(form, "prompt"), model_id: formString(form, "model_id") }, timeoutMs: SLOW_MS });
        return { message: "New cover made." };
      case "pdf":
        await seFetch(`${base}/pdf`, { method: "POST", timeoutMs: SLOW_MS });
        return { message: "PDF made. Download it below to check it." };
      case "publish":
        await seFetch(`${base}/publish`, { method: "POST", timeoutMs: SLOW_MS });
        return { message: "Published. The book is on the Free guides page." };
      case "unpublish":
        await seFetch(`${base}/unpublish`, { method: "POST", timeoutMs: SLOW_MS });
        return { message: "Taken off the Free guides page." };
      case "delete":
        await seFetch(`${base}/delete`, { method: "POST", timeoutMs: SLOW_MS });
        throw redirect("/app/social/free-books");
      default:
        throw new SocialEngineError(`Unknown action: ${intent}`);
    }
  });
};

function chaptersOf(book: FreeBook): BookChapter[] {
  return book.outline.map((item, i) => book.chapters[i] || { title: item.title, body: "" });
}

export default function FreeBookPage() {
  const data = useLoaderData<typeof loader>();
  const result = useActionData<typeof action>();
  const { busy } = useBusy();
  const [editing, setEditing] = useState(false);
  usePolling(Boolean(data.book && bookBusy(data.book)), 5_000);
  useEffect(() => {
    if (result && result.intent === "edit" && result.ok) setEditing(false);
  }, [result]);
  if (data.error || !data.book || !data.settings) return <LoadError error={data.error || "Book not found."} />;

  const { book, settings } = data;
  const working = bookBusy(book);
  const status = BOOK_STATUS[book.status] || { label: book.status, tone: "neutral" as const };
  const chapters = chaptersOf(book);
  const done = chapters.filter((chapter) => chapter.body.trim()).length;
  const written = book.kind === "written";
  const complete = written ? book.outline.length > 0 && done === book.outline.length : Boolean(book.pdf_path);
  const blocked = book.warnings.length > 0 || !complete || (!written && !book.cover_path);

  return (
    <div className="sa-stack-lg">
      <div className="sa-spread">
        <div className="sa-stack-sm">
          <Link to="/app/social/free-books" className="sa-small">← Free books</Link>
          <h2 style={{ margin: 0 }}>{book.title || "(untitled)"}</h2>
          {book.subtitle ? <p className="sa-muted" style={{ margin: 0 }}>{book.subtitle}</p> : null}
        </div>
        <div className="sa-row">
          <Badge tone={status.tone}>{status.label}</Badge>
          {book.published ? <Badge tone="success">On the site</Badge> : <Badge>Not on the site</Badge>}
        </div>
      </div>

      <ActionBanner result={result} />
      {book.status === "planning" ? <Banner tone="info">Planning the title and chapters. This page updates by itself.</Banner> : null}
      {book.status === "writing" ? <Banner tone="info">Writing: {done} of {book.outline.length} chapters done. This page updates by itself.</Banner> : null}
      {book.status === "failed" && book.error ? <Banner tone="critical" title="It stopped">{book.error}</Banner> : null}
      {book.warnings.length ? (
        <Banner tone="warning" title="Reword these before publishing">
          <ul style={{ margin: 0 }}>{book.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>
        </Banner>
      ) : null}

      <div className="sa-grid sa-grid-2">
        <Card>
          <SectionHeader title="Cover" description="Grok paints the artwork; the title is set in the brand type on top, so the lettering is always clean." />
          <div className="sa-row sa-row-top" style={{ gap: 16 }}>
            <BookCover book={book} width={180} />
            <Form method="post" className="sa-stack sa-grow">
              <Hidden values={{ intent: "cover" }} />
              <Field label="What the artwork should show" help="Optional. Left empty, it suits the title.">
                <textarea name="prompt" rows={3} maxLength={1000} defaultValue={book.cover_prompt} className="sa-input" placeholder="e.g. soft morning light on a linen bed, eucalyptus" />
              </Field>
              {data.image_models.length ? (
                <Field label="Image model">
                  <select name="model_id" className="sa-input" defaultValue={book.cover_model_id || data.image_models[0]?.id}>
                    {data.image_models.map((model) => <option key={model.id} value={model.id}>{model.label}</option>)}
                  </select>
                </Field>
              ) : <p className="sa-error-text">No active image model on the Models page.</p>}
              <div className="sa-form-actions">
                <button type="submit" className="sa-btn" disabled={busy || working || !data.image_models.length}>{book.cover_art_path ? "Make a new cover" : "Make the cover"}</button>
              </div>
              {written && book.cover_art_path ? <p className="sa-muted sa-small">The cover with its title appears after Make PDF.</p> : null}
            </Form>
          </div>
        </Card>

        <Card>
          <SectionHeader title="PDF and the site" description={<>Published books are on <a href={settings.page_url} target="_blank" rel="noreferrer">the Free guides page</a>. People enter their email, are tagged with this book, and get the download.</>} />
          <div className="sa-stack">
            <div className="sa-row">
              {written ? (
                <Form method="post"><Hidden values={{ intent: "pdf" }} />
                  <button type="submit" className="sa-btn" disabled={busy || working || !complete}>Make PDF</button>
                </Form>
              ) : null}
              {book.pdf_src ? <a className="sa-btn" href={book.pdf_src} download={`${book.handle}.pdf`}>Download the PDF</a> : null}
            </div>
            <div className="sa-row">
              <Form method="post"><Hidden values={{ intent: "publish" }} />
                <button type="submit" className="sa-btn sa-btn-primary" disabled={busy || working || blocked}>{book.published ? "Update on the site" : "Publish"}</button>
              </Form>
              {book.published ? (
                <Form method="post"><Hidden values={{ intent: "unpublish" }} />
                  <button type="submit" className="sa-btn" disabled={busy}>Take off the site</button>
                </Form>
              ) : null}
            </div>
            {!complete ? <p className="sa-muted sa-small">{written ? "Write every chapter first." : "This book has no PDF."}</p> : null}
            {!written && !book.cover_path ? <p className="sa-muted sa-small">Add a cover first.</p> : null}
            {written ? <p className="sa-muted sa-small">Publishing remakes the PDF, so your latest edits always go out.</p> : null}
          </div>
        </Card>
      </div>

      {written ? (
        <Card>
          <SectionHeader
            title="Contents"
            description={book.outline.length ? `${done} of ${book.outline.length} chapters written.` : "No outline yet."}
            actions={book.outline.length ? <button type="button" className="sa-btn" disabled={working} onClick={() => setEditing(!editing)}>{editing ? "Stop editing" : "Edit"}</button> : null}
          />
          {editing ? <EditForm book={book} chapters={chapters} busy={busy} /> : (
            <div className="sa-stack">
              {book.blurb ? <p>{book.blurb}</p> : null}
              {chapters.map((chapter, index) => (
                <div key={index} className="sa-stack-sm">
                  <h3 style={{ margin: 0 }}>{index + 1}. {book.outline[index]?.title}</h3>
                  <p className="sa-muted sa-small" style={{ margin: 0 }}>{book.outline[index]?.summary}</p>
                  {chapter.body ? <div className="sa-prewrap">{chapter.body}</div> : <p className="sa-muted">Not written yet.</p>}
                  {chapter.body ? (
                    <details>
                      <summary className="sa-small">Rewrite this chapter with notes</summary>
                      <Form method="post" className="sa-stack-sm">
                        <Hidden values={{ intent: "rewrite", index }} />
                        <textarea name="notes" rows={3} className="sa-input" placeholder="What to change: a story to add, a point to drop, a different tone…" />
                        <div><button type="submit" className="sa-btn sa-btn-sm" disabled={busy || working}>Rewrite</button></div>
                      </Form>
                    </details>
                  ) : null}
                </div>
              ))}
            </div>
          )}
          <div className="sa-divider" />
          <div className="sa-row sa-row-top" style={{ gap: 24 }}>
            {book.outline.length && done < book.outline.length ? (
              <Form method="post" className="sa-row sa-row-top">
                <Hidden values={{ intent: "write" }} />
                <ModelSelect choices={data.model_choices} value={book.model_choice} />
                <button type="submit" className="sa-btn sa-btn-primary" disabled={busy || working} style={{ alignSelf: "flex-end" }}>{done ? "Write the rest" : "Write chapters"}</button>
              </Form>
            ) : null}
            <Form method="post" className="sa-row sa-row-top"
              onSubmit={(event) => { if (done && !window.confirm("Planning again replaces the outline and every written chapter. Carry on?")) event.preventDefault(); }}>
              <Hidden values={{ intent: "plan" }} />
              <ModelSelect choices={data.model_choices} value={book.model_choice} />
              <button type="submit" className="sa-btn" disabled={busy || working} style={{ alignSelf: "flex-end" }}>{book.outline.length ? "Plan again" : "Plan the book"}</button>
            </Form>
          </div>
        </Card>
      ) : (
        <Card>
          <SectionHeader title="Details" description="Shown on the Free guides page." />
          <EditForm book={book} chapters={[]} busy={busy} />
        </Card>
      )}

      <Form method="post" onSubmit={(event) => { if (!window.confirm(`Delete "${book.title}"${book.published ? " and take it off the site" : ""}? This can't be undone.`)) event.preventDefault(); }}>
        <Hidden values={{ intent: "delete" }} />
        <button type="submit" className="sa-btn sa-btn-critical" disabled={busy || working}>Delete this book</button>
      </Form>
    </div>
  );
}

function EditForm({ book, chapters, busy }: { book: FreeBook; chapters: BookChapter[]; busy: boolean }) {
  return (
    <Form method="post" className="sa-stack">
      <Hidden values={{ intent: "edit", outline_count: book.kind === "written" ? book.outline.length : 0 }} />
      <Field label="Title"><input name="title" required maxLength={200} defaultValue={book.title} className="sa-input" /></Field>
      <Field label="Subtitle"><input name="subtitle" maxLength={300} defaultValue={book.subtitle} className="sa-input" /></Field>
      <Field label="Blurb" help="Two or three sentences for the Free guides page."><textarea name="blurb" rows={3} maxLength={1200} defaultValue={book.blurb} className="sa-input" /></Field>
      {book.kind === "written" ? book.outline.map((item, index) => (
        <div key={index} className="sa-stack-sm sa-fieldset">
          <Field label={`Chapter ${index + 1} title`}><input name={`outline_title_${index}`} required maxLength={200} defaultValue={item.title} className="sa-input" /></Field>
          <Field label="What it covers"><textarea name={`outline_summary_${index}`} rows={2} maxLength={1000} defaultValue={item.summary} className="sa-input" /></Field>
          <Field label="Text" help="## starts a heading, - starts a bullet."><textarea name={`chapter_body_${index}`} rows={12} maxLength={60000} defaultValue={chapters[index]?.body || ""} className="sa-input" /></Field>
        </div>
      )) : null}
      <div className="sa-form-actions"><button type="submit" className="sa-btn sa-btn-primary" disabled={busy}>Save</button></div>
    </Form>
  );
}
