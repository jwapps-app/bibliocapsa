"use client";

import { useState, useEffect, useRef } from "react";
import { VirtuosoGrid } from "react-virtuoso";
import { COLS_CLASS } from "@/lib/grid";
import { CoverBadges } from "./CoverBadges";
import Link from "next/link";
import { publicUrl, thumbUrl, type ShelfBook } from "@/lib/api";

/** Virtualized grid for a shelf's books (can be large, e.g. "Highly Rated").
 *  Only on-screen cards are rendered; windows into the existing <main> scroller. */
export function ShelfGrid({ books, cols }: { books: ShelfBook[]; cols: number }) {
  const [scrollParent, setScrollParent] = useState<HTMLElement | null>(null);
  const anchorRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setScrollParent((anchorRef.current?.closest("main") as HTMLElement) ?? null);
  }, []);

  const cls = `virtual-list grid ${COLS_CLASS[cols] ?? "grid-cols-3"} gap-2.5 md:gap-7`;

  return (
    <div ref={anchorRef}>
      {scrollParent ? (
        <VirtuosoGrid
          data={books}
          customScrollParent={scrollParent}
          overscan={800}
          listClassName={cls}
          itemContent={(_i, book) => <ShelfCard book={book} />}
        />
      ) : (
        <div className={cls}>
          {books.slice(0, 24).map((book, i) => <ShelfCard key={i} book={book} />)}
        </div>
      )}
    </div>
  );
}

function ShelfCard({ book }: { book: ShelfBook }) {
  return (
    <Link prefetch={false} href={book.book_source === "native" ? `/books/${book.book_id}?source=native` : `/books/${book.book_id}`}
      className="group flex flex-col">
      <div className="relative aspect-[2/3] w-full overflow-hidden rounded-sm cover-shadow group-hover:cover-shadow-hover transition-all duration-300 group-hover:-translate-y-1">
        {book.has_cover && book.cover_url ? (
          <img src={thumbUrl(publicUrl(book.cover_url) ?? "")}
            alt={book.title}
            className="w-full h-full object-cover" loading="lazy" />
        ) : (
          <div className="no-cover w-full h-full flex items-center justify-center p-3">
            <p className="text-center leading-tight" style={{ fontFamily: "var(--serif)", fontSize: "0.65rem", color: "var(--parchment-dim)", opacity: 0.5 }}>{book.title}</p>
          </div>
        )}
        {book.series_name && book.series_index != null && (
          <div className="absolute top-1.5 left-1.5 w-6 h-6 rounded-sm flex items-center justify-center" style={{ background: "rgba(0,0,0,0.75)" }}>
            <span style={{ fontFamily: "var(--mono)", fontSize: "0.6rem", color: "var(--gold-light)" }}>
              {book.series_index % 1 === 0 ? Math.floor(book.series_index) : book.series_index}
            </span>
          </div>
        )}
        <CoverBadges isDual={book.book_source !== "native" && !!book.has_physical}
          isNative={book.book_source === "native"}
          isRead={book.reading_status === "read"} location={book.location} />
        {book.percentage != null && (
          <div className="absolute bottom-0 left-0 right-0">
            <div style={{ height: "4px", background: "rgba(0,0,0,0.6)" }}>
              <div style={{ height: "4px", width: `${Math.min(100, Math.round(book.percentage * 100))}%`, background: "var(--gold)" }} />
            </div>
            <div style={{ background: "rgba(0,0,0,0.6)", fontFamily: "var(--mono)", fontSize: "0.55rem", color: "var(--gold-light)", textAlign: "center", padding: "1px 0" }}>
              {Math.round(book.percentage * 100)}%
            </div>
          </div>
        )}
      </div>
      {/* Every card must be the same height — VirtuosoGrid assumes uniform item
          size, and mixed heights make it correct the scroll mid-flight (fast
          up/down jitter). So the title reserves both clamped lines and the
          physical label always occupies its row. */}
      <div className="mt-2 px-0.5">
        <div className="leading-tight line-clamp-2 min-h-[2.5em]" style={{ fontFamily: "var(--serif)", fontSize: "0.85rem", color: "var(--parchment)" }}>{book.title}</div>
        <div className="truncate mt-0.5" style={{ fontFamily: "var(--body)", fontSize: "0.78rem", color: "var(--parchment-dim)" }}>{(book.authors || []).join(", ")}</div>
        <div className="flex items-center overflow-hidden"
             style={{ fontFamily: "var(--mono)", fontSize: "0.55rem", letterSpacing: "0.06em",
                      color: "#c9933a", opacity: 0.8, marginTop: "2px", height: "0.85rem" }}>
          {book.book_source === "native" ? `physical${book.location ? ` · ${book.location}` : ""}` : ""}
        </div>
      </div>
    </Link>
  );
}
