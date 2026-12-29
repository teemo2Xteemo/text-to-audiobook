import { useCallback, useEffect, useState } from "react";

import { continueWithEdge as continueWithEdgeRequest, createJob, getJob, toApiError } from "../api/client";
import { ApiError, type CreateJobInput, type JobStatusResponse } from "../api/types";
import { LAST_JOB_STORAGE_KEY } from "../lib/constants";
import { isTerminalStatus } from "../lib/jobUi";
import { isTransientError, retryDelayMs } from "../lib/retry";

export type JobView =
  | { status: "idle" }
  | { status: "loading"; job?: JobStatusResponse }
  | { status: "success"; job: JobStatusResponse }
  | { status: "error"; error: ApiError; job?: JobStatusResponse };

function failedJobError(job: JobStatusResponse): ApiError {
  return new ApiError(job.error_type ?? "TRANSLATION_FAILED", job.message ?? "job failed", 200);
}

/** Failures in a row before the user is told. One lost request is not news. */
const RECONNECTING_AFTER = 3;

export function jobFromView(view: JobView): JobStatusResponse | undefined {
  if (view.status === "idle") {
    return undefined;
  }
  return view.job;
}

export function useJob(): JobView & {
  submit: (input: CreateJobInput) => Promise<void>;
  continueWithEdge: (jobId: string) => Promise<void>;
  refresh: (jobId: string) => Promise<void>;
  continuing: boolean;
  continueError: string | null;
  /** The server stopped answering. The job goes on there and polling continues. */
  reconnecting: boolean;
} {
  const [view, setView] = useState<JobView>({ status: "idle" });
  const [continuing, setContinuing] = useState(false);
  const [continueError, setContinueError] = useState<string | null>(null);
  const [failures, setFailures] = useState(0);
  // A job whose first read failed has an id but no view yet.
  const [watchedId, setWatchedId] = useState<string | null>(null);

  const applyJob = useCallback((job: JobStatusResponse) => {
    if (job.status === "completed") {
      setView({ status: "success", job });
      return;
    }
    if (job.status === "failed") {
      setView({ status: "error", error: failedJobError(job), job });
      return;
    }
    setView({ status: "loading", job });
  }, []);

  const pollOnce = useCallback(
    async (jobId: string) => {
      const job = await getJob(jobId);
      setFailures(0);
      applyJob(job);
    },
    [applyJob],
  );

  useEffect(() => {
    if (view.status !== "loading" || (view.job && isTerminalStatus(view.job.status))) {
      return;
    }
    const jobId = view.job?.job_id ?? watchedId;
    if (!jobId) {
      return;
    }
    const timer = window.setTimeout(() => {
      void pollOnce(jobId).catch((error: unknown) => {
        if (isTransientError(error)) {
          setFailures((count) => count + 1);
          return;
        }
        setView((current) => ({
          status: "error",
          error: toApiError(error),
          job: current.status === "idle" ? undefined : current.job,
        }));
      });
    }, retryDelayMs(failures));
    return () => window.clearTimeout(timer);
  }, [view, pollOnce, failures, watchedId]);

  /** Read a job for the first time. If the server is away, polling takes over. */
  const follow = useCallback(
    async (jobId: string) => {
      try {
        await pollOnce(jobId);
      } catch (error) {
        if (!isTransientError(error)) {
          throw error;
        }
        setWatchedId(jobId);
        setFailures(1);
      }
    },
    [pollOnce],
  );

  useEffect(() => {
    const stored = sessionStorage.getItem(LAST_JOB_STORAGE_KEY);
    if (!stored) {
      return;
    }
    setView({ status: "loading" });
    void follow(stored).catch((error: unknown) => {
      const apiError = toApiError(error);
      if (apiError.status === 404) {
        sessionStorage.removeItem(LAST_JOB_STORAGE_KEY);
        setView({ status: "idle" });
        return;
      }
      setView({ status: "error", error: apiError });
    });
  }, [follow]);

  const submit = useCallback(
    async (input: CreateJobInput) => {
      setFailures(0);
      setWatchedId(null);
      setView({ status: "loading" });
      try {
        const created = await createJob(input);
        sessionStorage.setItem(LAST_JOB_STORAGE_KEY, created.job_id);
        await follow(created.job_id);
      } catch (error) {
        setView({ status: "error", error: toApiError(error) });
      }
    },
    [follow],
  );

  const continueWithEdge = useCallback(
    async (jobId: string) => {
      setFailures(0);
      setContinuing(true);
      setContinueError(null);
      try {
        await continueWithEdgeRequest(jobId);
        applyJob(await getJob(jobId));
      } catch (error) {
        const apiError = toApiError(error);
        try {
          const latest = await getJob(jobId);
          if (latest.status !== "failed") {
            applyJob(latest);
            return;
          }
        } catch {
          // Keep the original failure when the follow-up read also fails.
        }
        setContinueError(apiError.message);
        setView((current) => {
          if (current.status === "idle") {
            return { status: "error", error: apiError };
          }
          if (current.status === "error") {
            return current;
          }
          return { status: "error", error: apiError, job: current.job };
        });
      } finally {
        setContinuing(false);
      }
    },
    [applyJob],
  );

  /** Read a finished job again. Polling resumes if it is running now. */
  const refresh = useCallback(
    async (jobId: string) => {
      try {
        await pollOnce(jobId);
      } catch {
        // The job on screen is still the last known state.
      }
    },
    [pollOnce],
  );

  return {
    ...view,
    submit,
    refresh,
    continueWithEdge,
    continuing,
    continueError,
    reconnecting: view.status === "loading" && failures >= RECONNECTING_AFTER,
  };
}
