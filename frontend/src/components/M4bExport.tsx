import { useEffect, useState } from "react";

import { buildM4b, getM4b, toApiError } from "../api/client";
import type { M4bState } from "../api/types";
import { CHAPTER_POLL_INTERVAL_MS } from "../lib/constants";
import { apiBaseUrl } from "../lib/env";
import { playerSrc } from "../lib/jobUi";

type M4bExportProps = {
  jobId: string;
  /** Changes when a chapter file was replaced, so the state is read again. */
  revision: number;
};

export function M4bExport({ jobId, revision }: M4bExportProps) {
  const [state, setState] = useState<M4bState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const building = state?.status === "building";

  useEffect(() => {
    let cancelled = false;
    getM4b(jobId)
      .then((next) => {
        if (!cancelled) {
          setState(next);
        }
      })
      .catch(() => {
        // Keep the last known state. A build in progress is asked for again.
        if (!cancelled) {
          setState((current) => (current ? { ...current } : current));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [jobId, revision, tick]);

  useEffect(() => {
    if (!building) {
      return;
    }
    const timer = window.setTimeout(
      () => setTick((current) => current + 1),
      CHAPTER_POLL_INTERVAL_MS,
    );
    return () => window.clearTimeout(timer);
  }, [building, state]);

  async function build() {
    setError(null);
    try {
      setState(await buildM4b(jobId));
    } catch (cause) {
      setError(toApiError(cause).message);
    }
  }

  if (!state) {
    return null;
  }
  const stale = state.status === "stale";
  const message = error ?? (state.status === "failed" ? state.message : null);

  return (
    <div className="m4b-export">
      {building ? (
        <span role="status">
          {state.progress > 0
            ? `Building M4B… ${Math.round(state.progress * 100)}%`
            : "M4B is waiting to start…"}
        </span>
      ) : null}
      {state.download_url ? (
        <a className="btn-download" href={playerSrc(apiBaseUrl(), state.download_url)} download>
          {stale ? "Download old M4B" : "Download M4B"}
        </a>
      ) : null}
      {!building && state.status !== "ready" ? (
        <button type="button" className="btn-download" onClick={() => void build()}>
          {stale ? "Rebuild M4B" : "Build M4B"}
        </button>
      ) : null}
      {message ? (
        <p role="alert" className="alert-banner alert-error">
          {message}
        </p>
      ) : null}
    </div>
  );
}
