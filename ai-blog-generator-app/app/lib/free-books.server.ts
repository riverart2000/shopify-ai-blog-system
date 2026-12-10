import type { FreeBook } from "../components/social/FreeBooks";
import { signedBookFileUrl } from "./social-engine.server";

/** Add signed links to a book's site cover, cover art and PDF (updated_at busts the browser cache). */
export function withBookLinks(book: FreeBook): FreeBook {
  return {
    ...book,
    cover_src: book.cover_path ? signedBookFileUrl(book.id, "cover", book.updated_at) : "",
    art_src: book.cover_art_path ? signedBookFileUrl(book.id, "art", book.updated_at) : "",
    pdf_src: book.pdf_path ? signedBookFileUrl(book.id, "pdf", book.updated_at) : "",
  };
}
