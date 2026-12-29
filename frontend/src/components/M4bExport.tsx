import { useEffect, useState } from "react";

import { buildM4b, getM4b, toApiError } from "../api/client";
import type { M4bState } from "../api/types";
import { CHAPTER_POLL_INTERVAL_MS } from "../lib/constants";
import { apiBaseUrl } from "../lib/env";
import { playerSrc } from "../lib/jobUi";
import { isTransientError, retryDelayMs } from "../lib/retry";
import { SaveLink, SaveRow } from "./SaveRow";

type M4bExportProps = {
  jobId: string;
  /** Changes when a chapter file was replaced, so the state is read again. */
  revision: number;
};

export function M4bExport({ jobId, revision }: M4bExportProps) {
  const [state, setState] = useState<M4bState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const [failures, setFailures] = useState(0);
  const building = state?.status === "building";

  useEffect(() => {
    let cancelled = false;
    getM4b(jobId)
      .then((next) => {
        if (!cancelled) {
          setState(next);
          setFailures(0);
        }
      })
      .catch((cause: unknown) => {
        // Keep the last known state and ask again.
        if (!cancelled && isTransientError(cause)) {
          setFailures((count) => count + 1);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [jobId, revision, tick]);

  useEffect(() => {
    if (!building && failures === 0) {
      return;
    }
    const timer = window.setTimeout(
      () => setTick((current) => current + 1),
      failures > 0 ? retryDelayMs(failures) : CHAPTER_POLL_INTERVAL_MS,
    );
    return () => window.clearTimeout(timer);
  }, [building, failures, state]);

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
  // A build that waits for a worker reports no progress yet.
  const waiting = building && state.progress === 0;
  const percent = Math.round(state.progress * 100);

  return (
    <SaveRow
      title="One audiobook file"
      detail={
        stale ? "Out of date: a chapter has changed" : building ? null : "M4B with chapter marks"
      }
      below={
        <>
          {building ? (
            <div className="m4b-progress">
              <span role="status">
                {waiting ? "M4B is waiting to start…" : `Building M4B… ${percent}%`}
              </span>
              <div className="bar bar-thin" aria-hidden="true">
                <div style={{ width: `${percent}%` }} />
              </div>
            </div>
          ) : null}
          {stale && state.download_url ? (
            <a className="text-link" href={playerSrc(apiBaseUrl(), state.download_url)} download>
              Save the old M4B
            </a>
          ) : null}
          {message ? (
            <p role="alert" className="error-text">
              {message}
            </p>
          ) : null}
        </>
      }
    >
      {state.status === "ready" && state.download_url ? (
        <SaveLink href={state.download_url} label="Save M4B" main />
      ) : building ? null : (
        <button
          type="button"
          className="button button-main"
          aria-label={stale ? "Rebuild M4B" : "Build M4B"}
          onClick={() => void build()}
        >
          {stale ? "Rebuild" : "Build"}
        </button>
      )}
    </SaveRow>
  );
}
