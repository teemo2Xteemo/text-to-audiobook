import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import App from "./App";
import { JOB_ID, capabilitiesFixture, jsonResponse, queuedJob } from "./test/fixtures";
import { LAST_JOB_STORAGE_KEY, LIBRARY_STORAGE_KEY, THEME_STORAGE_KEY } from "./lib/constants";

afterEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function mockFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    return handler(url, init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("App", () => {
  it("creates a job from paste, polls, and plays completed audio", async () => {
    const user = userEvent.setup();
    let polls = 0;
    mockFetch((url, init) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.endsWith("/api/jobs") && init?.method === "POST") {
        return jsonResponse({ job_id: JOB_ID, status: "queued" }, 202);
      }
      if (url.endsWith(`/api/jobs/${JOB_ID}`)) {
        polls += 1;
        if (polls === 1) {
          return jsonResponse(queuedJob());
        }
        if (polls === 2) {
          return jsonResponse(
            queuedJob({
              status: "translating",
              stage: "translating",
              chunk_current: 12,
              chunk_total: 35,
            }),
          );
        }
        return jsonResponse(
          queuedJob({
            status: "completed",
            stage: "completed",
            chunk_current: 35,
            chunk_total: 35,
            audio_url: `/api/jobs/${JOB_ID}/audio`,
          }),
        );
      }
      return jsonResponse({ error_type: "INVALID_INPUT", message: `unexpected ${url}` }, 500);
    });

    render(<App />);
    await screen.findByLabelText("Paste your text");
    expect(screen.queryByRole("button", { name: /cancel/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
    await user.type(screen.getByLabelText("Paste your text"), "Once upon a time");
    await user.click(screen.getByRole("button", { name: "Create audiobook" }));
    expect(await screen.findByText("Waiting to start")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Once upon a time" })).toHaveFocus();
    expect(
      await screen.findByText("part 12 of 35", undefined, { timeout: 3000 }),
    ).toBeInTheDocument();
    const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    await user.click(
      await screen.findByRole("button", { name: "Play audiobook" }, { timeout: 3000 }),
    );
    expect(play).toHaveBeenCalledTimes(1);
    const player = screen.getByLabelText("Audiobook audio");
    expect(player).toHaveAttribute("src", `/api/jobs/${JOB_ID}/audio`);
    expect(sessionStorage.getItem(LAST_JOB_STORAGE_KEY)).toBe(JOB_ID);
  });

  it("keeps a running job in the list, opens it again, and drops one the server lost", async () => {
    const user = userEvent.setup();
    const gone = "22222222-2222-4222-8222-222222222222";
    localStorage.setItem(
      LIBRARY_STORAGE_KEY,
      JSON.stringify([
        { id: JOB_ID, name: "harbour.txt", createdAt: "2026-01-01T00:00:00Z" },
        { id: gone, name: "lost.txt", createdAt: "2026-01-01T00:00:00Z" },
      ]),
    );
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.endsWith(gone)) {
        return jsonResponse({ error_type: "INVALID_INPUT", message: "job not found" }, 404);
      }
      return jsonResponse(queuedJob({ status: "translating", chunk_total: 4 }));
    });
    render(<App />);
    await user.click(await screen.findByRole("button", { name: /harbour\.txt\s*Being made/ }));
    expect(await screen.findByRole("heading", { name: "harbour.txt" })).toBeInTheDocument();
    expect(sessionStorage.getItem(LAST_JOB_STORAGE_KEY)).toBe(JOB_ID);

    await user.click(screen.getByRole("button", { name: "New audiobook" }));
    expect(await screen.findByLabelText("Paste your text")).toHaveValue("");
    expect(screen.getByRole("button", { name: /harbour\.txt/ })).toBeInTheDocument();
    expect(screen.queryByText("lost.txt")).toBeNull();
    expect(sessionStorage.getItem(LAST_JOB_STORAGE_KEY)).toBeNull();
  });

  it("keeps an unsent story while another job is looked at, and focuses the start page", async () => {
    const user = userEvent.setup();
    localStorage.setItem(
      LIBRARY_STORAGE_KEY,
      JSON.stringify([{ id: JOB_ID, name: "harbour.txt", createdAt: "2026-01-01T00:00:00Z" }]),
    );
    mockFetch((url) =>
      jsonResponse(
        url.endsWith("/api/capabilities") ? capabilitiesFixture : queuedJob({ status: "completed" }),
      ),
    );
    render(<App />);
    await user.type(await screen.findByLabelText("Paste your text"), "Once upon a time");
    await user.click(await screen.findByRole("button", { name: /harbour/ }));
    await screen.findByRole("heading", { name: "harbour.txt" });
    await user.click(screen.getByRole("button", { name: "New audiobook" }));
    expect(screen.getByLabelText("Paste your text")).toHaveValue("Once upon a time");
    expect(screen.getByRole("heading", { name: "Start with a story" })).toHaveFocus();
  });

  it.each([
    ["failed", "Once upon a time"],
    ["completed", ""],
  ] as const)("after a %s job the form holds %j", async (status, story) => {
    const user = userEvent.setup();
    mockFetch((url, init) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      return init?.method === "POST" && url.endsWith("/api/jobs")
        ? jsonResponse({ job_id: JOB_ID, status: "queued" }, 202)
        : jsonResponse(queuedJob({ status }));
    });
    render(<App />);
    await user.type(await screen.findByLabelText("Paste your text"), "Once upon a time");
    await user.click(screen.getByRole("button", { name: "Create audiobook" }));
    await screen.findByText(status === "failed" ? /could not be finished/ : /audiobook is ready/);
    await user.click(screen.getByRole("button", { name: "New audiobook" }));
    expect(screen.getByLabelText("Paste your text")).toHaveValue(story);
  });

  it("cannot make two jobs while the first request is on its way", async () => {
    const user = userEvent.setup();
    let posts = 0;
    mockFetch((url, init) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (init?.method === "POST" && url.endsWith("/api/jobs")) {
        posts += 1;
        return new Promise<Response>(() => undefined);
      }
      return jsonResponse({}, 500);
    });
    render(<App />);
    await user.type(await screen.findByLabelText("Paste your text"), "Once upon a time");
    await user.click(screen.getByRole("button", { name: "Create audiobook" }));
    await user.click(screen.getByRole("button", { name: "Story to audiobook" }));
    expect(screen.getByRole("button", { name: "Creating…" })).toBeDisabled();
    expect(posts).toBe(1);
  });

  it("keeps the story when the server cannot be reached", async () => {
    const user = userEvent.setup();
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      throw new TypeError("Failed to fetch");
    });
    render(<App />);
    await user.type(await screen.findByLabelText("Paste your text"), "Once upon a time");
    await user.click(screen.getByRole("button", { name: "Create audiobook" }));
    expect(await screen.findByText("Cannot reach the server")).toBeInTheDocument();
    expect(screen.getByLabelText("Paste your text")).toHaveValue("Once upon a time");
  });

  it("shows a translation download for a completed subtitle job", async () => {
    sessionStorage.setItem(LAST_JOB_STORAGE_KEY, JOB_ID);
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.endsWith(`/api/jobs/${JOB_ID}`)) {
        return jsonResponse(
          queuedJob({
            status: "completed",
            stage: "completed",
            mode: "subtitle",
            chunk_current: 2,
            chunk_total: 2,
            line_total: 3,
            audio_url: null,
            document_url: `/api/jobs/${JOB_ID}/document`,
            document_format: "srt",
          }),
        );
      }
      return jsonResponse({ error_type: "INVALID_INPUT", message: `unexpected ${url}` }, 500);
    });
    render(<App />);
    expect(await screen.findByText("Your translation is ready: 3 lines.")).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Save translation" });
    expect(link).toHaveAttribute("href", `/api/jobs/${JOB_ID}/document`);
    expect(screen.queryByRole("button", { name: "Play audiobook" })).toBeNull();
  });

  it("restores the last job from sessionStorage", async () => {
    sessionStorage.setItem(LAST_JOB_STORAGE_KEY, JOB_ID);
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.endsWith(`/api/jobs/${JOB_ID}`)) {
        return jsonResponse(
          queuedJob({
            status: "completed",
            stage: "completed",
            chunk_current: 3,
            chunk_total: 3,
            audio_url: `/api/jobs/${JOB_ID}/audio`,
          }),
        );
      }
      return jsonResponse({ error_type: "INVALID_INPUT", message: `unexpected ${url}` }, 500);
    });
    render(<App />);
    const save = await screen.findByRole("link", { name: "Save MP3" });
    expect(save).toHaveAttribute("href", `/api/jobs/${JOB_ID}/audio`);
    // A job from before the list existed is added to it.
    expect(localStorage.getItem(LIBRARY_STORAGE_KEY)).toContain(JOB_ID);
  });

  it("keeps the single audiobook download when a narrate job is one span", async () => {
    sessionStorage.setItem(LAST_JOB_STORAGE_KEY, JOB_ID);
    const fetchMock = mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.endsWith(`/api/jobs/${JOB_ID}`)) {
        return jsonResponse(
          queuedJob({
            status: "completed",
            stage: "completed",
            mode: "narrate",
            source_language: "en-US",
            target_language: "en-US",
            chunk_current: 1,
            chunk_total: 1,
            chapters_total: 1,
            chapters_ready: 1,
            chapters_url: `/api/jobs/${JOB_ID}/chapters`,
            audio_url: `/api/jobs/${JOB_ID}/audio`,
          }),
        );
      }
      return jsonResponse({ error_type: "INVALID_INPUT", message: `unexpected ${url}` }, 500);
    });
    render(<App />);
    const download = await screen.findByRole("link", { name: "Save MP3" });
    expect(download).toHaveAttribute("href", `/api/jobs/${JOB_ID}/audio`);
    expect(screen.queryByRole("region", { name: "Chapters" })).toBeNull();
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/chapters"))).toBe(false);
  });

  it("shows chapter downloads and the audiobook file when several chapters are ready", async () => {
    sessionStorage.setItem(LAST_JOB_STORAGE_KEY, JOB_ID);
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.includes(`/api/jobs/${JOB_ID}/chapters`)) {
        return jsonResponse({
          job_id: JOB_ID,
          total: 2,
          ready: 2,
          failed: 0,
          matched: 2,
          offset: 0,
          limit: 100,
          partial: false,
          items: [],
        });
      }
      if (url.endsWith(`/api/jobs/${JOB_ID}`)) {
        return jsonResponse(
          queuedJob({
            status: "completed",
            stage: "completed",
            mode: "narrate",
            source_language: "en-US",
            target_language: "en-US",
            chunk_current: 2,
            chunk_total: 2,
            chapters_total: 2,
            chapters_ready: 2,
            chapters_url: `/api/jobs/${JOB_ID}/chapters`,
            zip_url: `/api/jobs/${JOB_ID}/chapters.zip`,
            audio_url: `/api/jobs/${JOB_ID}/audio`,
          }),
        );
      }
      return jsonResponse({ error_type: "INVALID_INPUT", message: `unexpected ${url}` }, 500);
    });
    render(<App />);
    expect(await screen.findByRole("region", { name: "Chapters" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Save chapters as ZIP" })).toHaveAttribute(
      "href",
      `/api/jobs/${JOB_ID}/chapters.zip`,
    );
    expect(screen.getByRole("link", { name: "Save MP3" })).toHaveAttribute(
      "href",
      `/api/jobs/${JOB_ID}/audio`,
    );
  });

  it("shows error_type from a failed create envelope", async () => {
    const user = userEvent.setup();
    mockFetch((url, init) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      if (url.endsWith("/api/jobs") && init?.method === "POST") {
        return jsonResponse(
          { error_type: "UNSUPPORTED_LANGUAGE", message: "language not available" },
          400,
        );
      }
      return jsonResponse({ error_type: "INVALID_INPUT", message: `unexpected ${url}` }, 500);
    });
    render(<App />);
    await screen.findByLabelText("Paste your text");
    await user.type(screen.getByLabelText("Paste your text"), "Once upon a time");
    await user.click(screen.getByRole("button", { name: "Create audiobook" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("UNSUPPORTED_LANGUAGE: language not available");
    expect(alert.textContent).not.toMatch(/Traceback|at Object\./);
  });

  it("persists theme mode in localStorage and toggles correctly", async () => {
    const user = userEvent.setup();
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      return jsonResponse({}, 200);
    });

    render(<App />);
    const toggleBtn = await screen.findByRole("button", { name: "Toggle color theme" });
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    // The system setting counts until the user picks a theme.
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBeNull();

    await user.click(toggleBtn);
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");

    await user.click(toggleBtn);
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
  });

  it("initializes with saved theme from localStorage on load", async () => {
    localStorage.setItem(THEME_STORAGE_KEY, "dark");
    mockFetch((url) => {
      if (url.endsWith("/api/capabilities")) {
        return jsonResponse(capabilitiesFixture);
      }
      return jsonResponse({}, 200);
    });

    render(<App />);
    await screen.findByRole("button", { name: "Toggle color theme" });
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });
});
