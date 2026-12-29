import { useEffect, useState } from "react";

import type { ChapterListItem, JobStatusResponse } from "../api/types";
import { PAGE_SIZE, type ChapterFilter, type Chapters } from "../hooks/useChapters";
import type { PlayerState } from "../hooks/usePlayer";
import { chapterSrc, chapterTitle } from "../lib/chapters";
import { formatBytes, formatClock } from "../lib/jobUi";
import { ConfirmDialog } from "./ConfirmDialog";
import { Icon } from "./Icon";

type ChapterListProps = {
  job: JobStatusResponse;
  chapters: Chapters;
  player: PlayerState;
};

function statusText(item: ChapterListItem, ended: boolean): string {
  switch (item.status) {
    case "ready":
      return item.merge_failed ? "Not in the full audiobook yet" : "Ready";
    case "generating":
      return ended ? "Making again" : "Reading aloud";
    case "pending":
      return ended ? "Not made" : "Waiting";
    case "failed":
      return item.error_type === "TTS_FAILED" ? "Speech failed" : "Failed";
  }
}

const rowId = (ordinal: number) => `chapter-${ordinal}`;

export function ChapterList({ job, chapters, player }: ChapterListProps) {
  const { total, ready, failed, items, ended, matched, page, pageCount, filter } = chapters;
  const [openRow, setOpenRow] = useState<number | null>(null);
  const [asking, setAsking] = useState<ChapterListItem | null>(null);
  const [scrollTo, setScrollTo] = useState<number | null>(null);
  const playingOrdinal = player.track?.ordinal ?? null;

  useEffect(() => {
    if (scrollTo !== null && items.some((item) => item.ordinal === scrollTo)) {
      document.getElementById(rowId(scrollTo))?.scrollIntoView?.({ block: "center" });
      setScrollTo(null);
    }
  }, [items, scrollTo]);

  // The button that was pressed is gone when its chapter is being made.
  const [focusRow, setFocusRow] = useState<number | null>(null);
  useEffect(() => {
    if (focusRow !== null && asking === null) {
      document.getElementById(rowId(focusRow))?.focus();
      setFocusRow(null);
    }
  }, [asking, focusRow]);

  function retry(item: ChapterListItem, force: boolean) {
    if (filter === "failed") {
      // The chapter leaves this filter now. Show it where its progress can be seen.
      chapters.showChapter(item.ordinal);
      setScrollTo(item.ordinal);
    }
    setFocusRow(item.ordinal);
    void chapters.retryOne(item, force);
  }

  // A filter that lost its last chapter would leave an empty list behind.
  const { changeFilter } = chapters;
  useEffect(() => {
    if (filter === "failed" && failed === 0) {
      changeFilter("all");
    }
  }, [changeFilter, failed, filter]);

  const filters: { value: ChapterFilter; label: string }[] = [
    { value: "all", label: `All ${total}` },
    { value: "ready", label: `Ready ${ready}` },
    ...(failed > 0 ? [{ value: "failed" as const, label: `Failed ${failed}` }] : []),
  ];

  function row(item: ChapterListItem) {
    const title = chapterTitle(item);
    const download = chapterSrc(item, true);
    const current = item.ordinal === playingOrdinal;
    const sounding = current && player.playing;
    const canRetry = ended && item.status !== "generating" && item.status !== "ready";
    const canRemake = ended && item.status === "ready" && !item.merge_failed;
    const open = openRow === item.ordinal;
    const otherEngine =
      item.tts_engine && job.tts_engine && item.tts_engine !== job.tts_engine
        ? item.tts_engine
        : null;
    return (
      <li
        key={item.ordinal}
        id={rowId(item.ordinal)}
        tabIndex={-1}
        className={`chapter chapter-${item.status}${current ? " chapter-current" : ""}`}
      >
        <span className="chapter-number">{item.ordinal}</span>
        <span className="chapter-title">{title}</span>
        <span className="chapter-length">
          {item.duration_ms ? formatClock(item.duration_ms) : ""}
          {item.size_bytes ? <small>{formatBytes(item.size_bytes)}</small> : null}
        </span>
        <span className={otherEngine ? "chapter-status chapter-status-mixed" : "chapter-status"}>
          <span>
            {current ? (sounding ? "Playing" : "Paused") : statusText(item, ended)}
            {otherEngine ? `, voice by ${otherEngine}` : ""}
          </span>
          {item.message && item.status !== "generating" ? (
            <small className="error-text">{item.message}</small>
          ) : null}
        </span>
        <span className="chapter-actions">
          {item.download_url ? (
            <button
              type="button"
              className="icon-button"
              aria-label={`${sounding ? "Pause" : "Play"} ${title}`}
              onClick={() => player.playChapter(item)}
            >
              <Icon name={sounding ? "pause" : "play"} />
            </button>
          ) : null}
          {canRetry || (ended && item.merge_failed) ? (
            <button
              type="button"
              className="button button-small"
              aria-label={`${item.merge_failed ? "Retry joining" : "Retry"} chapter ${item.ordinal}`}
              onClick={() => retry(item, false)}
            >
              <Icon name="redo" size={18} />
              Retry
            </button>
          ) : null}
          {download ? (
            <button
              type="button"
              className="icon-button phone-only"
              aria-label={`More for chapter ${item.ordinal}`}
              aria-expanded={open}
              onClick={() => setOpenRow(open ? null : item.ordinal)}
            >
              <Icon name="more" />
            </button>
          ) : null}
        </span>
        {download ? (
          <span className={open ? "chapter-more chapter-more-open" : "chapter-more"}>
            <a
              className="icon-button"
              href={download}
              download={item.filename}
              aria-label={`Save ${title}`}
              title="Save"
            >
              <Icon name="down" />
              <span className="phone-only">Save</span>
            </a>
            {canRemake ? (
              <button
                type="button"
                className="icon-button"
                aria-label={`Make again: chapter ${item.ordinal}`}
                title="Make again"
                onClick={() => setAsking(item)}
              >
                <Icon name="redo" />
                <span className="phone-only">Make again</span>
              </button>
            ) : null}
          </span>
        ) : null}
      </li>
    );
  }

  return (
    <section className="chapters" aria-label="Chapters">
      <div className="chapter-tools">
        <fieldset className="segmented">
          <legend className="sr-only">Show chapters</legend>
          {filters.map(({ value, label }) => (
            <label key={value}>
              <input
                type="radio"
                name="chapter-filter"
                checked={filter === value}
                onChange={() => changeFilter(value)}
              />
              <span>{label}</span>
            </label>
          ))}
        </fieldset>
        <label className="search">
          <Icon name="search" size={18} />
          <input
            type="search"
            aria-label="Search chapters"
            placeholder="Title or number"
            value={chapters.query}
            onChange={(event) => chapters.setQuery(event.target.value)}
          />
        </label>
      </div>

      {pageCount > 1 || total > PAGE_SIZE ? (
        <div className="chapter-pages">
          <label htmlFor="chapter-page">Chapters</label>
          <select
            id="chapter-page"
            value={page}
            onChange={(event) => chapters.setPage(Number(event.target.value))}
          >
            {Array.from({ length: pageCount }, (_, index) => (
              <option key={index} value={index}>
                {index * PAGE_SIZE + 1} to {Math.min((index + 1) * PAGE_SIZE, matched)}
              </option>
            ))}
          </select>
          {playingOrdinal !== null ? (
            <button
              type="button"
              className="button"
              onClick={() => {
                chapters.showChapter(playingOrdinal);
                setScrollTo(playingOrdinal);
              }}
            >
              Go to playing
            </button>
          ) : null}
        </div>
      ) : null}

      {chapters.error ?? chapters.retryError ? (
        <p role="alert" className="error-text">
          {chapters.error ?? chapters.retryError}
        </p>
      ) : null}

      <div className="sheet">
        <div className="chapter-heads" aria-hidden="true">
          <span>No.</span>
          <span>Chapter</span>
          <span>Length</span>
          <span>Status</span>
          <span>Actions</span>
        </div>
        <ol className="chapter-rows" aria-label="Chapter list">
          {items.map(row)}
        </ol>
        {items.length === 0 && (chapters.loaded || !chapters.error) ? (
          <p className="empty">
            {chapters.loaded
              ? "No chapter matches. Try a number or another word."
              : "Loading chapters…"}
          </p>
        ) : null}
      </div>

      {asking ? (
        <ConfirmDialog
          title={`Make chapter ${asking.ordinal} again?`}
          confirmLabel="Make again"
          cancelLabel="Keep this one"
          onCancel={() => setAsking(null)}
          onConfirm={() => {
            retry(asking, true);
            setAsking(null);
          }}
        >
          The new recording replaces the one you have now. An M4B file built earlier will need a
          rebuild.
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
