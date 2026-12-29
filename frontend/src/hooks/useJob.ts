import { useCallback, useEffect, useRef, useState } from "react";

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
  /** Returns the id of the new job, or null when the server refused it. */
  submit: (input: CreateJobInput) => Promise<string | null>;
  open: (jobId: string) => void;
  /** Leave the job. It goes on at the server. */
  close: () => void;
  /** The job on screen, also while its first read is on the way. */
  activeId: string | null;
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
  const [activeId, setActiveId] = useState<string | null>(null);
  // Answers that arrive after the user moved to another job are dropped.
  const activeRef = useRef<string | null>(null);
  const creating = useRef(false);

  const activate = useCallback((jobId: string | null) => {
    activeRef.current = jobId;
    setActiveId(jobId);
    setFailures(0);
    setContinueError(null);
    if (jobId) {
      sessionStorage.setItem(LAST_JOB_STORAGE_KEY, jobId);
    } else {
      sessionStorage.removeItem(LAST_JOB_STORAGE_KEY);
    }
  }, []);

  const applyJob = useCallback((job: JobStatusResponse) => {
    if (job.job_id !== activeRef.current) {
      return;
    }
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
    const jobId = activeId;
    if (!jobId || (!view.job && failures === 0)) {
      return;
    }
    const timer = window.setTimeout(() => {
      void pollOnce(jobId).catch((error: unknown) => {
        if (activeRef.current !== jobId) {
          return;
        }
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
  }, [view, pollOnce, failures, activeId]);

  /** Read a job for the first time. If the server is away, polling takes over. */
  const follow = useCallback(
    async (jobId: string) => {
      try {
        await pollOnce(jobId);
      } catch (error) {
        if (!isTransientError(error)) {
          throw error;
        }
        if (activeRef.current === jobId) {
          setFailures(1);
        }
      }
    },
    [pollOnce],
  );

  const open = useCallback(
    (jobId: string) => {
      activate(jobId);
      setView({ status: "loading" });
      void follow(jobId).catch((error: unknown) => {
        if (activeRef.current !== jobId) {
          return;
        }
        const apiError = toApiError(error);
        if (apiError.status === 404) {
          activate(null);
          setView({ status: "idle" });
          return;
        }
        setView({ status: "error", error: apiError });
      });
    },
    [activate, follow],
  );

  const close = useCallback(() => {
    if (creating.current) {
      // A request that is on its way still makes a job. Leaving would allow a second one.
      return;
    }
    activate(null);
    setView({ status: "idle" });
  }, [activate]);

  useEffect(() => {
    const stored = sessionStorage.getItem(LAST_JOB_STORAGE_KEY);
    if (stored) {
      open(stored);
    }
  }, [open]);

  const submit = useCallback(
    async (input: CreateJobInput) => {
      if (creating.current) {
        return null;
      }
      creating.current = true;
      activate(null);
      setView({ status: "loading" });
      try {
        const created = await createJob(input);
        activate(created.job_id);
        // The caller can name the job before its first status arrives.
        void follow(created.job_id).catch((error: unknown) => {
          if (activeRef.current === created.job_id) {
            setView({ status: "error", error: toApiError(error) });
          }
        });
        return created.job_id;
      } catch (error) {
        setView({ status: "error", error: toApiError(error) });
        return null;
      } finally {
        creating.current = false;
      }
    },
    [activate, follow],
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
        if (activeRef.current !== jobId) {
          return;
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
    open,
    close,
    activeId,
    refresh,
    continueWithEdge,
    continuing,
    continueError,
    reconnecting: view.status === "loading" && failures >= RECONNECTING_AFTER,
  };
}
