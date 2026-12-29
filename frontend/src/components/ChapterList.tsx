import { useEffect, useRef, useState } from "react";

import { getChapters, retryChapter, retryJob, toApiError } from "../api/client";
import type { ChapterAudioStatus, ChapterListItem, JobStatusResponse } from "../api/types";
import { CHAPTER_POLL_INTERVAL_MS } from "../lib/constants";
import { apiBaseUrl } from "../lib/env";
import { formatBytes, formatClock, isTerminalStatus, playerSrc } from "../lib/jobUi";
import { M4bExport } from "./M4bExport";

const PAGE_SIZE = 100;

type ChapterListProps = {
  job: JobStatusResponse;
  /** A retry settled, so the job and its merged audio may have changed. */
  onChaptersChanged?: () => void;
};

function chapterSrc(item: ChapterListItem, download: boolean): string | null {
  if (!item.download_url) {
    return null;
  }
  const params = new URLSearchParams();
  if (download) {
    params.set("download", "1");
  }
  if (item.generation && item.generation > 1) {
    params.set("v", String(item.generation));
  }
  const suffix = params.size > 0 ? `?${params.toString()}` : "";
  return playerSrc(apiBaseUrl(), `${item.download_url}${suffix}`);
}

type Filter = "all" | ChapterAudioStatus;

export function ChapterList({ job, onChaptersChanged }: ChapterListProps) {
  const total = job.chapters_total ?? 0;
  const ready = job.chapters_ready ?? 0;
  const failed = job.chapters_failed ?? 0;
  const [items, setItems] = useState<ChapterListItem[]>([]);
  const [page, setPage] = useState(0);
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [matched, setMatched] = useState(total);
  const [playing, setPlaying] = useState<{ src: string; title: string } | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [retryError, setRetryError] = useState<string | null>(null);
  const [regenerating, setRegenerating] = useState(0);
  const [reload, setReload] = useState(0);
  const [revision, setRevision] = useState(0);
  const wasRegenerating = useRef(false);
  const notifyChanged = useRef(onChaptersChanged);
  notifyChanged.current = onChaptersChanged;

  useEffect(() => {
    const handle = window.setTimeout(() => setAppliedQuery(query.trim()), 300);
    return () => window.clearTimeout(handle);
  }, [query]);

  useEffect(() => {
    const audio = audioRef.current;
    if (!playing || !audio) {
      return;
    }
    audio.scrollIntoView?.({ block: "nearest" });
    // The browser may refuse to start sound. The player is then on screen to press.
    void audio.play()?.catch(() => undefined);
  }, [playing]);

  useEffect(() => {
    setPage(0);
  }, [filter, appliedQuery, job.job_id]);

  useEffect(() => {
    if (total <= 1 || !job.chapters_url) {
      return;
    }
    let cancelled = false;
    void getChapters(job.job_id, {
      offset: page * PAGE_SIZE,
      limit: PAGE_SIZE,
      status: filter === "all" ? undefined : filter,
      q: appliedQuery || undefined,
    })
      .then((response) => {
        if (!cancelled) {
          setItems(response.items);
          setMatched(response.matched);
          setRegenerating(response.regenerating ?? 0);
          setError(null);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setError("Could not load chapters.");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [job.job_id, job.chapters_url, total, ready, failed, page, filter, appliedQuery, reload]);

  useEffect(() => {
    if (regenerating > 0) {
      wasRegenerating.current = true;
      const timer = window.setInterval(
        () => setReload((current) => current + 1),
        CHAPTER_POLL_INTERVAL_MS,
      );
      return () => window.clearInterval(timer);
    }
    if (!wasRegenerating.current) {
      return;
    }
    wasRegenerating.current = false;
    setRevision((current) => current + 1);
    notifyChanged.current?.();
    // The worker queues the final merge just after the last chapter, so look once more.
    const timer = window.setTimeout(() => notifyChanged.current?.(), CHAPTER_POLL_INTERVAL_MS);
    return () => window.clearTimeout(timer);
  }, [regenerating]);

  async function runRetry(request: () => Promise<unknown>, after: () => void) {
    setRetryError(null);
    try {
      await request();
      after();
    } catch (cause) {
      setRetryError(toApiError(cause).message);
    }
  }

  if (total <= 1) {
    return null;
  }

  const partial = ready < total;
  const ended = isTerminalStatus(job.status);
  const zipHref = job.zip_url ? playerSrc(apiBaseUrl(), job.zip_url) : null;
  const pageCount = Math.max(1, Math.ceil(matched / PAGE_SIZE));

  return (
    <section className="panel chapter-panel" aria-label="Chapters">
      <div className="panel-header">
        <div>
          <span className="section-eyebrow">Chapters</span>
          <h2>
            {ready} / {total} ready
            {failed > 0 ? ` · ${failed} failed` : ""}
          </h2>
        </div>
        {job.status === "failed" && partial ? (
          <button
            type="button"
            className="btn-download"
            disabled={regenerating > 0}
            onClick={() =>
              void runRetry(
                () => retryJob(job.job_id),
                () => notifyChanged.current?.(),
              )
            }
          >
            Retry unfinished chapters
          </button>
        ) : null}
        {zipHref ? (
          <a className="btn-download" href={zipHref} download>
            {partial ? `Download ready chapters (${ready}/${total}) as ZIP` : "Download all (ZIP)"}
          </a>
        ) : null}
      </div>

      {ended && !partial ? <M4bExport jobId={job.job_id} revision={revision} /> : null}
      {retryError ? (
        <p role="alert" className="alert-banner alert-error">
          {retryError}
        </p>
      ) : null}

      <div className="chapter-toolbar">
        <label>
          Filter
          <select
            aria-label="Filter chapters"
            value={filter}
            onChange={(event) => setFilter(event.target.value as Filter)}
          >
            <option value="all">All</option>
            <option value="ready">Ready</option>
            <option value="failed">Failed</option>
            <option value="pending">Pending</option>
            <option value="generating">Generating</option>
          </select>
        </label>
        <label>
          Search
          <input
            aria-label="Search chapters"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Title or number"
          />
        </label>
      </div>

      {error ? (
        <p role="alert" className="alert-banner alert-error">
          {error}
        </p>
      ) : null}

      <div className="chapter-table-wrap">
        <table className="chapter-table">
          <caption className="sr-only">Chapter audio</caption>
          <thead>
            <tr>
              <th scope="col">#</th>
              <th scope="col">Title</th>
              <th scope="col">Duration</th>
              <th scope="col">Size</th>
              <th scope="col">Status</th>
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => {
              const title = item.title || item.title_source || `Chapter ${item.ordinal}`;
              const href = chapterSrc(item, true);
              const playHref = chapterSrc(item, false);
              const canRetry = ended && item.status !== "generating";
              const again = item.status === "ready" && !item.merge_failed;
              const retryLabel = again
                ? "Regenerate"
                : item.merge_failed
                  ? "Retry merge"
                  : "Retry";
              return (
                <tr key={item.ordinal}>
                  <td>{String(item.ordinal).padStart(4, "0")}</td>
                  <td>{title}</td>
                  <td>{item.duration_ms ? formatClock(item.duration_ms) : "—"}</td>
                  <td>{item.size_bytes ? formatBytes(item.size_bytes) : "—"}</td>
                  <td>
                    {item.status}
                    {item.tts_engine ? ` · ${item.tts_engine}` : ""}
                    {item.message && item.status !== "generating" ? (
                      <small className="chapter-error">{item.message}</small>
                    ) : null}
                  </td>
                  <td>
                    <div className="chapter-actions">
                      {playHref ? (
                        <button
                          type="button"
                          className="btn-download"
                          aria-label={`Play ${title}`}
                          onClick={() => setPlaying({ src: playHref, title })}
                        >
                          Play
                        </button>
                      ) : null}
                      {href ? (
                        <a
                          className="btn-download"
                          href={href}
                          download={item.filename}
                          aria-label={`Download ${title}`}
                        >
                          Download
                        </a>
                      ) : null}
                      {canRetry ? (
                        <button
                          type="button"
                          className="btn-download"
                          aria-label={`${retryLabel} chapter ${item.ordinal}`}
                          onClick={() =>
                            void runRetry(
                              () => retryChapter(job.job_id, item.ordinal, { force: again }),
                              () => setReload((current) => current + 1),
                            )
                          }
                        >
                          {retryLabel}
                        </button>
                      ) : null}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {pageCount > 1 ? (
        <div className="chapter-pager">
          <button type="button" disabled={page === 0} onClick={() => setPage((current) => current - 1)}>
            Previous
          </button>
          <span>
            Page {page + 1} / {pageCount}
          </span>
          <button
            type="button"
            disabled={page + 1 >= pageCount}
            onClick={() => setPage((current) => current + 1)}
          >
            Next
          </button>
        </div>
      ) : null}

      {playing ? (
        <div className="chapter-player">
          <p>{playing.title}</p>
          <audio ref={audioRef} controls src={playing.src} aria-label="Chapter audio" />
        </div>
      ) : null}
    </section>
  );
}
