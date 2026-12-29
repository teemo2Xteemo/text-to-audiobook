import { useCallback, useEffect, useRef, useState } from "react";

import { getChapters, retryChapter, retryJob, toApiError } from "../api/client";
import type { ChapterListItem, JobStatusResponse } from "../api/types";
import { CHAPTER_POLL_INTERVAL_MS } from "../lib/constants";
import { isTerminalStatus } from "../lib/jobUi";
import { isTransientError, retryDelayMs } from "../lib/retry";

export const PAGE_SIZE = 100;

export type ChapterFilter = "all" | "ready" | "failed";

/**
 * The chapters of a job: one page of the list, retries, and an overview for the strip.
 * ``onChaptersChanged`` runs when a retry settled, so the job and its files may have changed.
 */
export function useChapters(job: JobStatusResponse, onChaptersChanged: () => void) {
  const total = job.chapters_total ?? 0;
  const jobReady = job.chapters_ready ?? 0;
  const jobFailed = job.chapters_failed ?? 0;
  const enabled = total > 1 && Boolean(job.chapters_url);

  const [items, setItems] = useState<ChapterListItem[]>([]);
  const [overview, setOverview] = useState<ChapterListItem[]>([]);
  const [page, setPage] = useState(0);
  const [filter, setFilter] = useState<ChapterFilter>("all");
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [matched, setMatched] = useState(total);
  const [loaded, setLoaded] = useState(false);
  // The list is newer than the job while single chapters are made again.
  const [ready, setReady] = useState(jobReady);
  const [failed, setFailed] = useState(jobFailed);
  const [failures, setFailures] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [retryError, setRetryError] = useState<string | null>(null);
  const [regenerating, setRegenerating] = useState(0);
  const [reload, setReload] = useState(0);
  const [revision, setRevision] = useState(0);
  const wasRegenerating = useRef(false);
  const notifyChanged = useRef(onChaptersChanged);
  notifyChanged.current = onChaptersChanged;

  useEffect(() => {
    if (query.trim() === appliedQuery) {
      return;
    }
    const handle = window.setTimeout(() => {
      setAppliedQuery(query.trim());
      setPage(0);
    }, 300);
    return () => window.clearTimeout(handle);
  }, [query, appliedQuery]);

  const narrowed = filter !== "all" || appliedQuery !== "";
  const wantsOverview = total <= PAGE_SIZE;

  useEffect(() => {
    setReady(jobReady);
    setFailed(jobFailed);
  }, [jobReady, jobFailed, job.status]);

  useEffect(() => {
    if (failures === 0) {
      return;
    }
    const timer = window.setTimeout(
      () => setReload((current) => current + 1),
      retryDelayMs(failures),
    );
    return () => window.clearTimeout(timer);
  }, [failures]);

  useEffect(() => {
    if (!enabled) {
      return;
    }
    let cancelled = false;
    const list = getChapters(job.job_id, {
      offset: page * PAGE_SIZE,
      limit: PAGE_SIZE,
      status: filter === "all" ? undefined : filter,
      q: appliedQuery || undefined,
    });
    // The strip shows every chapter, also while the list is narrowed.
    const all =
      narrowed && wantsOverview ? getChapters(job.job_id, { offset: 0, limit: PAGE_SIZE }) : list;
    void Promise.all([list, all])
      .then(([response, everything]) => {
        if (cancelled) {
          return;
        }
        setItems(response.items);
        setMatched(response.matched);
        setRegenerating(response.regenerating ?? 0);
        setOverview(wantsOverview ? everything.items : []);
        setReady(response.ready);
        setFailed(response.failed);
        setLoaded(true);
        setError(null);
        setFailures(0);
      })
      .catch((cause: unknown) => {
        if (cancelled) {
          return;
        }
        setError("Could not load the chapters.");
        if (isTransientError(cause)) {
          setFailures((count) => count + 1);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [
    job.job_id,
    job.status,
    enabled,
    total,
    jobReady,
    jobFailed,
    page,
    filter,
    appliedQuery,
    narrowed,
    wantsOverview,
    reload,
  ]);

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
    notifyChanged.current();
    // The worker queues the final merge just after the last chapter, so look once more.
    const timer = window.setTimeout(() => notifyChanged.current(), CHAPTER_POLL_INTERVAL_MS);
    return () => window.clearTimeout(timer);
  }, [regenerating]);

  const run = useCallback(async (request: () => Promise<unknown>, after: () => void) => {
    setRetryError(null);
    try {
      await request();
      after();
    } catch (cause) {
      setRetryError(toApiError(cause).message);
    }
  }, []);

  /** ``force`` makes a chapter that is ready again. */
  const retryOne = useCallback(
    (item: ChapterListItem, force: boolean) =>
      run(
        () => retryChapter(job.job_id, item.ordinal, { force }),
        () => setReload((current) => current + 1),
      ),
    [job.job_id, run],
  );

  const retryUnfinished = useCallback(
    () =>
      run(
        () => retryJob(job.job_id),
        () => notifyChanged.current(),
      ),
    [job.job_id, run],
  );

  return {
    total,
    ready,
    failed,
    items,
    overview,
    matched,
    loaded,
    error,
    retryError,
    regenerating,
    /** Goes up when chapter files were replaced. */
    revision,
    ended: isTerminalStatus(job.status),
    page,
    setPage,
    pageCount: Math.max(1, Math.ceil(matched / PAGE_SIZE)),
    filter,
    changeFilter: (next: ChapterFilter) => {
      setFilter(next);
      setPage(0);
    },
    query,
    setQuery,
    /** Show the part of the whole list that holds this chapter. */
    showChapter: (ordinal: number) => {
      setFilter("all");
      setQuery("");
      setAppliedQuery("");
      setPage(Math.floor((ordinal - 1) / PAGE_SIZE));
    },
    retryOne,
    retryUnfinished,
  };
}

export type Chapters = ReturnType<typeof useChapters>;
