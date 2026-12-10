import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { Form, Link, redirect, useActionData, useLoaderData } from "react-router";

import { ModelSelect } from "../components/social/FounderScripts";
import { BOOK_STATUS, BookCover, bookBusy, type BooksLists, type FreeBook } from "../components/social/FreeBooks";
import { ActionBanner, Badge, Card, EmptyState, Field, Hidden, LoadError, SectionHeader, useBusy, usePolling } from "../components/social/ui";
import {
  SocialEngineError, errorFromResponse, errorMessage, formList, formString, runIntent, safeId, seFetch, seRequest,
} from "../lib/social-engine.server";
import { withBookLinks } from "../lib/free-books.server";
import { authenticate } from "../shopify.server";

export const handle = { title: "Free books" };

type ListResponse = BooksLists & { books: FreeBook[] };

export const loader = async ({ request }: LoaderFunctionArgs) => {
  await authenticate.admin(request);
  try {
    const data = await seFetch<ListResponse>("/free-books");
    return { ...data, books: data.books.map(withBookLinks), error: "" };
  } catch (error) {
    return { books: [] as FreeBook[], model_choices: [], image_models: [], notes: [], scripts: [], settings: null, error: errorMessage(error) };
  }
};

export const action = async ({ request }: ActionFunctionArgs) => {
  await authenticate.admin(request);
  const form = await request.formData();
  const intent = String(form.get("intent") || "");
  return runIntent(intent, async () => {
    switch (intent) {
      case "create": {
        const out = await seFetch<{ book: FreeBook }>("/free-books", {
          body: {
            title_idea: formString(form, "title_idea"), direction: formString(form, "direction"),
            note_ids: formList(form, "note_ids"), script_ids: formList(form, "script_ids"),
            model: formString(form, "model"), chapters: Number(formString(form, "chapters")) || 0,
          },
        });
        throw redirect(`/app/social/free-books/${safeId(out.book.id)}`);
      }
      case "ready": {
        const pdf = form.get("pdf");
        const cover = form.get("cover");
        if (!(pdf instanceof File) || !pdf.size) throw new SocialEngineError("Choose the PDF first.");
        const upstream = new FormData();
        upstream.set("title", formString(form, "title"));
        upstream.set("subtitle", formString(form, "subtitle"));
        upstream.set("blurb", formString(form, "blurb"));
        upstream.set("pdf", pdf, pdf.name);
        if (cover instanceof File && cover.size) upstream.set("cover", cover, cover.name);
        const response = await seRequest("/api/social-engine/free-books/ready", { forActiveBrand: true, method: "POST", body: upstream, timeoutMs: 300_000 });
        if (!response.ok) throw await errorFromResponse(response);
        const out = await response.json() as { book: FreeBook };
        throw redirect(`/app/social/free-books/${safeId(out.book.id)}`);
      }
      case "move": {
        await seFetch("/free-books/sort", { body: { order: formString(form, "order").split(",").filter(Boolean).map(safeId) }, timeoutMs: 120_000 });
        return { message: "Order saved. The Free guides page shows the books in this order." };
      }
      default:
        throw new SocialEngineError(`Unknown action: ${intent}`);
    }
  });
};

function moved(ids: string[], index: number, step: number): string {
  const order = [...ids];
  const [item] = order.splice(index, 1);
  order.splice(index + step, 0, item);
  return order.join(",");
}

export default function FreeBooksPage() {
  const data = useLoaderData<typeof loader>();
  const result = useActionData<typeof action>();
  const { busy } = useBusy();
  usePolling(data.books.some(bookBusy), 5_000);
  if (data.error || !data.settings) return <LoadError error={data.error || "Couldn't load free books."} />;
  const { books, settings } = data;
  const ids = books.map((book) => book.id);

  return (
    <div className="sa-stack-lg">
      <ActionBanner result={result} />
      <Card>
        <SectionHeader
          title="Free books"
          description={<>Books people get for their email on <a href={settings.page_url} target="_blank" rel="noreferrer">{settings.page_url}</a>. Published books show there in this order.</>}
        />
        {books.length ? (
          <div className="sa-stack">
            {books.map((book, index) => {
              const status = BOOK_STATUS[book.status] || { label: book.status, tone: "neutral" as const };
              return (
                <div key={book.id} className="sa-row sa-row-top" style={{ gap: 16 }}>
                  <BookCover book={book} width={72} />
                  <div className="sa-stack-sm sa-grow">
                    <Link to={`/app/social/free-books/${book.id}`} className="sa-strong">{book.title || "(untitled)"}</Link>
                    <div className="sa-row">
                      <Badge tone={status.tone}>{status.label}</Badge>
                      {book.published ? <Badge tone="success">On the site</Badge> : <Badge>Not on the site</Badge>}
                      {book.kind === "written" && book.outline.length
                        ? <span className="sa-muted">{book.chapters.filter((c) => c.body.trim()).length} of {book.outline.length} chapters written</span>
                        : null}
                    </div>
                    {book.blurb ? <p className="sa-muted sa-small">{book.blurb}</p> : null}
                  </div>
                  <Form method="post" className="sa-row">
                    <Hidden values={{ intent: "move" }} />
                    <button type="submit" name="order" value={moved(ids, index, -1)} className="sa-btn sa-btn-sm" disabled={busy || index === 0} aria-label={`Move ${book.title} up`}>↑</button>
                    <button type="submit" name="order" value={moved(ids, index, 1)} className="sa-btn sa-btn-sm" disabled={busy || index === books.length - 1} aria-label={`Move ${book.title} down`}>↓</button>
                  </Form>
                </div>
              );
            })}
          </div>
        ) : <EmptyState title="No books yet">Start one from your notes below, or add a PDF you already have.</EmptyState>}
      </Card>

      <div className="sa-grid sa-grid-2">
        <Card>
          <SectionHeader title="New book" description="Planned and written from your saved notes and scripts. You review the outline before any chapters are written." />
          <Form method="post" className="sa-stack">
            <Hidden values={{ intent: "create" }} />
            <Field label="Title idea"><input name="title_idea" required maxLength={200} className="sa-input" placeholder="e.g. The 10-minute evening reset" /></Field>
            <Field label="What it should cover" help="Who it's for, what they should be able to do after reading, anything to include or avoid.">
              <textarea name="direction" rows={5} className="sa-input" />
            </Field>
            <Field label="Notes to build on">
              {data.notes.length ? (
                <div className="sa-stack-sm">
                  {data.notes.map((note) => (
                    <label key={note.id} className="sa-choice"><input type="checkbox" name="note_ids" value={note.id} /> {note.first_line}</label>
                  ))}
                </div>
              ) : <p className="sa-muted sa-small">No saved notes yet (Founder videos → Your thoughts).</p>}
            </Field>
            <Field label="Scripts to build on">
              {data.scripts.length ? (
                <div className="sa-stack-sm">
                  {data.scripts.map((script) => (
                    <label key={script.id} className="sa-choice"><input type="checkbox" name="script_ids" value={script.id} /> {script.title}</label>
                  ))}
                </div>
              ) : <p className="sa-muted sa-small">No written scripts yet.</p>}
            </Field>
            <div className="sa-grid sa-grid-2">
              <ModelSelect choices={data.model_choices} value="" />
              <Field label="Chapters">
                <input type="number" name="chapters" min={settings.chapters_min} max={settings.chapters_max} defaultValue={settings.chapters_default} className="sa-input" />
              </Field>
            </div>
            <div className="sa-form-actions"><button type="submit" className="sa-btn sa-btn-primary" disabled={busy}>Plan the book</button></div>
          </Form>
        </Card>

        <Card>
          <SectionHeader title="Add a ready-made PDF" description="For a guide you already have. Add a cover image, or make one with Grok on the next page." />
          <Form method="post" encType="multipart/form-data" className="sa-stack">
            <Hidden values={{ intent: "ready" }} />
            <Field label="Title"><input name="title" required maxLength={200} className="sa-input" /></Field>
            <Field label="Subtitle"><input name="subtitle" maxLength={300} className="sa-input" /></Field>
            <Field label="Blurb" help="Two or three sentences shown on the Free guides page."><textarea name="blurb" rows={3} maxLength={1200} className="sa-input" /></Field>
            <Field label="PDF" help={`Up to ${settings.upload_max_mb} MB.`}><input type="file" name="pdf" accept="application/pdf" required className="sa-input" /></Field>
            <Field label="Cover image (optional)" help="PNG, JPEG or WebP, portrait."><input type="file" name="cover" accept="image/png,image/jpeg,image/webp" className="sa-input" /></Field>
            <div className="sa-form-actions"><button type="submit" className="sa-btn sa-btn-primary" disabled={busy}>Add the book</button></div>
          </Form>
        </Card>
      </div>
    </div>
  );
}
