import { useCallback, useEffect, useRef, useState } from "react";

import { Icon } from "./components/Icon";
import { JobForm } from "./components/JobForm";
import { JobScreen } from "./components/JobScreen";
import { Library } from "./components/Library";
import { Note, TechnicalDetails } from "./components/Note";
import { useCapabilities } from "./hooks/useCapabilities";
import { jobFromView, useJob } from "./hooks/useJob";
import { useLibrary } from "./hooks/useLibrary";
import type { CreateJobInput } from "./api/types";
import { THEME_STORAGE_KEY } from "./lib/constants";
import { friendlyError, isTerminalStatus } from "./lib/jobUi";
import { storyName, UNNAMED } from "./lib/library";

type ThemeMode = "dark" | "light";

function getInitialTheme(): ThemeMode {
  try {
    const stored = localStorage.getItem(THEME_STORAGE_KEY) || localStorage.getItem("theme");
    if (stored === "light" || stored === "dark") {
      return stored;
    }
  } catch {
    // Ignore restricted localStorage access
  }
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export default function App() {
  const capabilities = useCapabilities();
  const job = useJob();
  const library = useLibrary();
  const [theme, setTheme] = useState<ThemeMode>(getInitialTheme);
  const currentJob = jobFromView(job);
  const { activeId } = job;
  const { add, entries } = library;
  // The job made from the story that is still in the form.
  const [sentJobId, setSentJobId] = useState<string | null>(null);
  const [storyRevision, setStoryRevision] = useState(0);
  const startPage = useRef<HTMLElement | null>(null);
  const shownJobId = useRef<string | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
  }, [theme]);

  function toggleTheme() {
    const next = theme === "dark" ? "light" : "dark";
    setTheme(next);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // Ignore restricted localStorage access
    }
  }

  // A job from before the list existed is added when it is seen.
  const currentJobId = currentJob?.job_id;
  useEffect(() => {
    if (currentJobId) {
      add(currentJobId);
    }
  }, [add, currentJobId]);

  const create = useCallback(
    async (input: CreateJobInput) => {
      const id = await job.submit(input);
      if (id) {
        setSentJobId(id);
        add(id, storyName(input));
      }
    },
    [add, job.submit],
  );

  // Leaving a job: a story that failed stays in the form to try again, another one is done with.
  const wentWrong = useRef(false);
  useEffect(() => {
    if (activeId) {
      wentWrong.current = job.status === "error";
    }
  }, [activeId, job.status]);
  useEffect(() => {
    const left = shownJobId.current;
    shownJobId.current = activeId;
    if (left === null || activeId !== null) {
      return;
    }
    if (left === sentJobId) {
      setSentJobId(null);
      if (!wentWrong.current) {
        setStoryRevision((current) => current + 1);
      }
    }
    startPage.current?.querySelector("h1")?.focus();
  }, [activeId, sentJobId]);

  const createError = job.status === "error" && !activeId ? job.error : null;
  const openError = job.status === "error" && activeId && !currentJob ? job.error : null;
  // Polling ended with an answer that waiting does not fix, such as 404.
  const pollError =
    job.status === "error" && currentJob && !isTerminalStatus(currentJob.status) ? job.error : null;
  const name = entries.find((entry) => entry.id === activeId)?.name ?? UNNAMED;

  return (
    <div className="page">
      <header className="top">
        <button type="button" className="brand" onClick={job.close}>
          <svg aria-hidden="true" width="26" height="22" viewBox="0 0 26 22">
            <path
              d="M2 3v16M7 7v8M12 1v20M17 6v10M22 3v16"
              stroke="currentColor"
              strokeWidth="3"
              strokeLinecap="round"
            />
          </svg>
          <span>Story to audiobook</span>
        </button>
        <div className="top-actions">
          {activeId ? (
            <button type="button" className="button new-button" onClick={job.close}>
              <Icon name="plus" size={18} />
              <span>New audiobook</span>
            </button>
          ) : null}
          <button
            type="button"
            className="icon-button"
            aria-label="Toggle color theme"
            title={theme === "dark" ? "Light theme" : "Dark theme"}
            onClick={toggleTheme}
          >
            <Icon name={theme === "dark" ? "sun" : "moon"} />
          </button>
        </div>
      </header>

      {activeId && currentJob ? (
        <JobScreen
          key={activeId}
          job={currentJob}
          name={name}
          capabilities={capabilities.status === "success" ? capabilities.data : null}
          reconnecting={job.reconnecting}
          continuing={job.continuing}
          continueError={job.continueError}
          pollError={pollError}
          onReopen={() => job.open(activeId)}
          onContinueWithEdge={() => void job.continueWithEdge(activeId)}
          onRefresh={() => void job.refresh(activeId)}
        />
      ) : activeId ? (
        <main className="plain">
          <h1>{name}</h1>
          {openError ? (
            <Note
              tone="error"
              title={friendlyError(openError.error_type, openError.message).summary}
              actions={
                <button type="button" className="button" onClick={() => job.open(activeId)}>
                  Try again
                </button>
              }
            >
              <TechnicalDetails type={openError.error_type} message={openError.message} />
            </Note>
          ) : job.reconnecting ? (
            <Note title="Reconnecting…" tone="error">
              <span>The server is not answering. Your audiobook keeps its progress.</span>
            </Note>
          ) : (
            <p role="status" className="hint">
              Opening your audiobook…
            </p>
          )}
        </main>
      ) : null}

      {capabilities.status === "success" ? (
        <main ref={startPage} hidden={activeId !== null}>
          <JobForm
            capabilities={capabilities.data}
            hidden={activeId !== null}
            storyRevision={storyRevision}
            disabled={!activeId && job.status === "loading"}
            createErrorType={createError?.error_type}
            createErrorMessage={createError?.message}
            createStatus={createError?.status}
            onSubmit={(input) => void create(input)}
          >
            {activeId ? null : (
              <Library entries={entries} onOpen={job.open} onGone={library.remove} />
            )}
          </JobForm>
        </main>
      ) : activeId ? null : (
        <main className="plain">
          <h1>Start with a story</h1>
          {capabilities.status === "error" ? (
            <Note title="Cannot reach the server" tone="error">
              <span>Check that the app is running. This page tries again by itself.</span>
              <TechnicalDetails
                type={capabilities.error.error_type}
                message={capabilities.error.message}
              />
            </Note>
          ) : (
            <p role="status" className="hint">
              Loading languages and voices…
            </p>
          )}
        </main>
      )}
    </div>
  );
}
