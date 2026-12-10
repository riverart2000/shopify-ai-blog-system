import type { ModelChoice } from "./FounderScripts";
import type { Tone } from "./vocab";

export type BookChapter = { title: string; body: string };
export type BookOutlineItem = { title: string; summary: string };

export type FreeBook = {
  id: string;
  handle: string;
  kind: "written" | "ready";
  status: string;
  title: string;
  subtitle: string;
  blurb: string;
  direction: string;
  note_ids: string[];
  script_ids: string[];
  model_choice: string;
  chapters_count: number;
  outline: BookOutlineItem[];
  chapters: BookChapter[];
  cover_prompt: string;
  cover_model_id: string;
  cover_art_path: string;
  cover_path: string;
  pdf_path: string;
  published: number;
  sort: number;
  warnings: string[];
  error: string;
  created_at: number;
  updated_at: number;
  /** Signed app links, added by the loaders. */
  cover_src?: string;
  art_src?: string;
  pdf_src?: string;
};

export type BookSettings = {
  chapters_default: number;
  chapters_min: number;
  chapters_max: number;
  upload_max_mb: number;
  page_handle: string;
  page_url: string;
};

export type BooksLists = {
  model_choices: ModelChoice[];
  image_models: ModelChoice[];
  notes: { id: string; first_line: string; updated_at: number }[];
  scripts: { id: string; title: string; status: string }[];
  settings: BookSettings;
};

export const BOOK_STATUS: Record<string, { label: string; tone: Tone }> = {
  draft: { label: "Draft", tone: "neutral" },
  planning: { label: "Planning…", tone: "info" },
  planned: { label: "Outline ready", tone: "attention" },
  writing: { label: "Writing…", tone: "info" },
  written: { label: "Written", tone: "success" },
  ready: { label: "Ready-made", tone: "success" },
  failed: { label: "Stopped", tone: "critical" },
};

export function bookBusy(book: FreeBook): boolean {
  return book.status === "planning" || book.status === "writing";
}

export function BookCover({ book, width = 120 }: { book: FreeBook; width?: number }) {
  const src = book.cover_src || book.art_src;
  if (!src) return <div className="sa-thumb sa-placeholder" style={{ width, height: Math.round(width * 1.414) }}>No cover yet</div>;
  return <img src={src} alt={`Cover of ${book.title}`} width={width} style={{ borderRadius: 6, aspectRatio: "1 / 1.414", objectFit: "cover" }} />;
}
