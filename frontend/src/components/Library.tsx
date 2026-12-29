import { useEffect, useState } from "react";

import { getJob, toApiError } from "../api/client";
import type { JobStatusResponse } from "../api/types";
import { LIBRARY_POLL_INTERVAL_MS } from "../lib/constants";
import { isTerminalStatus, jobSummary } from "../lib/jobUi";
import type { LibraryEntry } from "../lib/library";

type LibraryProps = {
  entries: readonly LibraryEntry[];
  onOpen: (id: string) => void;
  /** The server no longer has this job. */
  onGone: (id: string) => void;
};

type Status = JobStatusResponse | "unreachable";

export function Library({ entries, onOpen, onGone }: LibraryProps) {
  const [statuses, setStatuses] = useState<Record<string, Status>>({});
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    async function readAll() {
      const settled = await Promise.all(
        entries.map(async ({ id }): Promise<Status | null> => {
          const known = statuses[id];
          if (known && known !== "unreachable" && isTerminalStatus(known.status)) {
            return known;
          }
          try {
            return await getJob(id);
          } catch (error) {
            return toApiError(error).status === 404 ? null : "unreachable";
          }
        }),
      );
      if (cancelled) {
        return;
      }
      const next: Record<string, Status> = {};
      entries.forEach(({ id }, index) => {
        const status = settled[index];
        if (status) {
          next[id] = status;
        } else {
          onGone(id);
        }
      });
      setStatuses(next);
      const waiting = Object.values(next).some(
        (status) => status === "unreachable" || !isTerminalStatus(status.status),
      );
      if (waiting) {
        timer = window.setTimeout(() => setTick((n) => n + 1), LIBRARY_POLL_INTERVAL_MS);
      }
    }
    void readAll();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
    // Each tick reads with the statuses of the render that planned it.
  }, [entries, onGone, tick]);

  if (entries.length === 0) {
    return null;
  }

  return (
    <section className="library" aria-labelledby="library-title">
      <h2 id="library-title">Your audiobooks</h2>
      <ul>
        {entries.map(({ id, name }) => {
          const status = statuses[id];
          const running =
            status !== undefined && status !== "unreachable" && !isTerminalStatus(status.status);
          return (
            <li key={id}>
              <button type="button" onClick={() => onOpen(id)}>
                <span className="library-name">{name}</span>
                <span className={running ? "library-status running" : "library-status"}>
                  {status === undefined
                    ? "Checking…"
                    : status === "unreachable"
                      ? "Server not answering"
                      : jobSummary(status)}
                </span>
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
