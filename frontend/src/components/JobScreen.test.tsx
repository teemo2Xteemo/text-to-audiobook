import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JOB_ID, jsonResponse, queuedJob } from "../test/fixtures";
import { ApiError, type JobStatusResponse } from "../api/types";
import { JobScreen } from "./JobScreen";

function Screen({
  job,
  onChaptersChanged = () => undefined,
  ...rest
}: {
  job: JobStatusResponse;
  onChaptersChanged?: () => void;
} & Partial<Parameters<typeof JobScreen>[0]>) {
  return (
    <JobScreen
      job={job}
      name="harbour.txt"
      capabilities={null}
      reconnecting={false}
      continuing={false}
      continueError={null}
      pollError={null}
      onReopen={() => undefined}
      onContinueWithEdge={() => undefined}
      onRefresh={onChaptersChanged}
      {...rest}
    />
  );
}

const chapters = {
  job_id: JOB_ID,
  total: 800,
  ready: 412,
  failed: 1,
  matched: 800,
  offset: 0,
  limit: 100,
  partial: true,
  items: [
    {
      ordinal: 1,
      index: 1,
      kind: "chapter",
      title: "Chương 1 Thiếu niên",
      title_source: "第一章",
      status: "ready",
      chunk_first: 1,
      chunk_last: 2,
      duration_ms: 462000,
      size_bytes: 7395000,
      filename: "0001 - Chương 1 Thiếu niên.mp3",
      download_url: `/api/jobs/${JOB_ID}/chapters/1/audio`,
      tts_engine: "fish",
    },
    {
      ordinal: 2,
      index: 2,
      kind: "chapter",
      title: "Chương 2",
      title_source: "第二章",
      status: "pending",
      chunk_first: 3,
      chunk_last: 4,
      filename: "0002 - Chương 2.mp3",
      download_url: null,
    },
  ],
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("JobScreen", () => {
  it("hides the list when the book is a single chapter", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(
      <Screen job={queuedJob({ chapters_total: 1, chapters_ready: 0 })} />,
    );
    expect(screen.queryByRole("region", { name: "Chapters" })).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("lists ready chapters, labels a partial zip, and refetches only when counts change", async () => {
    const user = userEvent.setup();
    let ready = 412;
    const fetchMock = vi.fn(async () => jsonResponse({ ...chapters, ready }));
    vi.stubGlobal("fetch", fetchMock);
    const job = queuedJob({
      status: "generating_audio",
      stage: "generating_audio",
      tts_engine: "edge",
      chapters_total: 800,
      chapters_ready: 412,
      chapters_failed: 1,
      chapters_url: `/api/jobs/${JOB_ID}/chapters`,
      zip_url: `/api/jobs/${JOB_ID}/chapters.zip`,
    });
    const view = render(<Screen job={job} />);
    expect(await screen.findByText("Chương 1 Thiếu niên")).toBeInTheDocument();
    expect(screen.getByText("Ready, voice by fish")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Save ready chapters as ZIP" })).toHaveAttribute(
      "href",
      `/api/jobs/${JOB_ID}/chapters.zip`,
    );
    const download = screen.getByRole("link", { name: /^Save Chương 1/ });
    expect(download).toHaveAttribute("href", `/api/jobs/${JOB_ID}/chapters/1/audio?download=1`);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    view.rerender(
      <Screen
        job={{ ...job, chunk_current: job.chunk_current + 1 }}
      />,
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);

    ready = 413;
    view.rerender(<Screen job={{ ...job, chapters_ready: 413 }} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(screen.getByLabelText("Ready 413")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Play Chương/ }));
    expect(screen.getByLabelText("Audiobook audio")).toHaveAttribute(
      "src",
      `/api/jobs/${JOB_ID}/chapters/1/audio`,
    );
  });

  describe("retry", () => {
    const failedItem = {
      ...chapters.items[1],
      status: "failed",
      error_type: "TTS_FAILED",
      message: "tts failed",
    };

    function failedJob() {
      return queuedJob({
        status: "failed",
        stage: "generating_audio",
        chapters_total: 2,
        chapters_ready: 1,
        chapters_failed: 1,
        chapters_url: `/api/jobs/${JOB_ID}/chapters`,
      });
    }

    function stubChapters(pages: object[]) {
      const posts: { url: string; body: unknown }[] = [];
      let last = pages[0];
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string, init?: RequestInit) => {
          if (init?.method === "POST") {
            posts.push({ url, body: init.body ? JSON.parse(String(init.body)) : null });
            return jsonResponse({ job_id: JOB_ID, ordinal: 2, status: "generating" }, 202);
          }
          last = pages.shift() ?? last;
          return jsonResponse(last);
        }),
      );
      return posts;
    }

    const page = (second: object, regenerating = 0) => ({
      ...chapters,
      total: 2,
      matched: 2,
      ready: 1,
      items: [chapters.items[0], second],
      regenerating,
    });

    afterEach(() => vi.useRealTimers());

    it("retries a failed chapter, follows it, and refreshes the job when it settles", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      const onChaptersChanged = vi.fn();
      const posts = stubChapters([
        page(failedItem),
        page({ ...failedItem, status: "generating" }, 1),
        page({ ...failedItem, status: "ready" }),
      ]);
      render(<Screen job={failedJob()} onChaptersChanged={onChaptersChanged} />);
      expect(await screen.findByText("tts failed")).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Retry chapter 2" }));
      expect(posts).toEqual([
        {
          url: `/api/jobs/${JOB_ID}/chapters/2/retry`,
          body: { force: false, stages: ["tts"] },
        },
      ]);
      expect(await screen.findByText("Making again")).toBeInTheDocument();
      expect(screen.queryByText("tts failed")).not.toBeInTheDocument();
      expect(onChaptersChanged).not.toHaveBeenCalled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      expect(await screen.findAllByText("Ready")).toHaveLength(2);
      expect(onChaptersChanged).toHaveBeenCalled();
    });

    it("reads a ready chapter again with force, only when the job has ended", async () => {
      const user = userEvent.setup();
      const posts = stubChapters([page(failedItem)]);
      const view = render(<Screen job={{ ...failedJob(), status: "generating_audio" }} />);
      await screen.findByText("Chương 1 Thiếu niên");
      expect(screen.queryByRole("button", { name: /^Make again/ })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Retry/ })).not.toBeInTheDocument();

      view.rerender(<Screen job={failedJob()} />);
      await user.click(screen.getByRole("button", { name: "Make again: chapter 1" }));
      await user.click(screen.getByRole("button", { name: "Keep this one" }));
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(posts).toEqual([]);

      await user.click(screen.getByRole("button", { name: "Make again: chapter 1" }));
      await user.click(screen.getByRole("button", { name: "Make again" }));
      expect(posts[0]).toEqual({
        url: `/api/jobs/${JOB_ID}/chapters/1/retry`,
        body: { force: true, stages: ["tts"] },
      });
    });

    it("only merges again when the new chapter did not reach the audiobook", async () => {
      const user = userEvent.setup();
      const posts = stubChapters([
        page({ ...chapters.items[0], ordinal: 2, merge_failed: true, message: "audio merge failed" }),
      ]);
      render(<Screen job={failedJob()} />);
      await user.click(await screen.findByRole("button", { name: "Retry joining chapter 2" }));
      expect(posts[0].body).toEqual({ force: false, stages: ["tts"] });
    });

    it("retries every unfinished chapter through the job", async () => {
      const user = userEvent.setup();
      const onChaptersChanged = vi.fn();
      const posts = stubChapters([page(failedItem)]);
      render(<Screen job={failedJob()} onChaptersChanged={onChaptersChanged} />);
      await user.click(await screen.findByRole("button", { name: "Retry 1 chapter" }));
      expect(posts[0].url).toBe(`/api/jobs/${JOB_ID}/retry`);
      await waitFor(() => expect(onChaptersChanged).toHaveBeenCalled());
    });

    it("plays the new file after a chapter was read again", async () => {
      stubChapters([page({ ...chapters.items[0], ordinal: 2, generation: 3 })]);
      render(<Screen job={failedJob()} />);
      const links = await screen.findAllByRole("link", { name: /^Save Chương/ });
      expect(links[1]).toHaveAttribute(
        "href",
        `/api/jobs/${JOB_ID}/chapters/1/audio?download=1&v=3`,
      );
    });
  });

  it("starts the chapter when Play is pressed", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(chapters)));
    const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(
      <Screen
        job={queuedJob({ chapters_total: 800, chapters_ready: 412, chapters_url: "/chapters" })}
      />,
    );
    await user.click(await screen.findByRole("button", { name: "Play Chương 1 Thiếu niên" }));
    expect(play).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Audiobook audio")).toHaveAttribute(
      "src",
      expect.stringContaining("/chapters/1/audio"),
    );
    expect(screen.getByRole("link", { name: "Save Chương 1 Thiếu niên" })).toBeInTheDocument();
  });

  describe("player", () => {
    const readyItem = (ordinal: number) => ({
      ...chapters.items[0],
      ordinal,
      title: `Part ${ordinal}`,
      download_url: `/c/${ordinal}`,
    });
    const waitingItem = (ordinal: number) => ({ ...chapters.items[1], ordinal, title: `Part ${ordinal}` });

    function stubBook(items: object[]) {
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          const params = new URL(url, "http://x").searchParams;
          const offset = Number(params.get("offset"));
          return jsonResponse({
            ...chapters,
            total: items.length,
            matched: items.length,
            items: items.slice(offset, offset + Number(params.get("limit"))),
          });
        }),
      );
      vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    }

    const running = queuedJob({
      status: "generating_audio",
      chapters_total: 4,
      chapters_ready: 2,
      chapters_url: "/chapters",
    });
    const audio = () => screen.getByLabelText("Audiobook audio");

    it("skips to the next chapter that is ready, also when one ends", async () => {
      const user = userEvent.setup();
      stubBook([readyItem(1), waitingItem(2), readyItem(3), waitingItem(4)]);
      render(<Screen job={running} />);
      await user.click(await screen.findByRole("button", { name: "Play Part 1" }));
      expect(audio()).toHaveAttribute("src", "/c/1");
      fireEvent.ended(audio());
      await waitFor(() => expect(audio()).toHaveAttribute("src", "/c/3"));
      await user.click(screen.getByRole("button", { name: "Next chapter" }));
      expect(await screen.findByText("No later chapter is ready.")).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Previous chapter" }));
      await waitFor(() => expect(audio()).toHaveAttribute("src", "/c/1"));
      expect(document.querySelectorAll("audio")).toHaveLength(1);
    });

    it("crosses pages of a long book and goes back to what is playing", async () => {
      const user = userEvent.setup();
      stubBook(Array.from({ length: 250 }, (_, index) => readyItem(index + 1)));
      render(<Screen job={{ ...running, chapters_total: 250, chapters_ready: 250 }} />);
      await user.click(await screen.findByRole("button", { name: "Play Part 100" }));
      await user.click(screen.getByRole("button", { name: "Next chapter" }));
      await waitFor(() => expect(audio()).toHaveAttribute("src", "/c/101"));
      expect(screen.queryByRole("button", { name: /Part 101$/ })).toBeNull();
      await user.click(screen.getByRole("button", { name: "Go to playing" }));
      expect(await screen.findByRole("button", { name: /Part 101$/ })).toBeInTheDocument();
      expect(screen.getByLabelText("Chapters", { selector: "select" })).toHaveValue("1");
    });

    it("says so when the browser cannot play the file", async () => {
      const user = userEvent.setup();
      stubBook([readyItem(1), readyItem(2)]);
      render(<Screen job={running} />);
      await user.click(await screen.findByRole("button", { name: "Play Part 1" }));
      fireEvent.error(audio());
      expect(screen.getByRole("alert")).toHaveTextContent(
        "The browser could not play this audio file.",
      );
    });
  });

  describe("on a finished book", () => {
    const item = (ordinal: number, status: string) => ({
      ...chapters.items[0],
      ordinal,
      title: `Part ${ordinal}`,
      status,
      size_bytes: 2048,
      download_url: status === "ready" ? `/c/${ordinal}` : null,
    });
    const broken = queuedJob({
      status: "failed",
      chapters_total: 3,
      chapters_ready: 1,
      chapters_failed: 2,
      chapters_url: "/chapters",
    });

    it("shows a retried chapter in the whole list with the new counts", async () => {
      const user = userEvent.setup();
      let retried = false;
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string, init?: RequestInit) => {
          if (init?.method === "POST") {
            retried = true;
            return jsonResponse({ job_id: JOB_ID, status: "queued" }, 202);
          }
          const all = [item(1, "ready"), item(2, retried ? "generating" : "failed"), item(3, "failed")];
          const status = new URL(url, "http://x").searchParams.get("status");
          const items = all.filter((entry) => !status || entry.status === status);
          return jsonResponse({
            ...chapters,
            total: 3,
            ready: 1,
            failed: retried ? 1 : 2,
            matched: items.length,
            regenerating: retried ? 1 : 0,
            items,
          });
        }),
      );
      render(<Screen job={broken} />);
      await user.click(await screen.findByLabelText("Failed 2"));
      await waitFor(() => expect(screen.queryByText("Part 1")).toBeNull());
      await user.click(screen.getByRole("button", { name: "Retry chapter 2" }));
      expect(await screen.findByText("Making again")).toBeInTheDocument();
      expect(screen.getByLabelText("Failed 1")).toBeInTheDocument();
      expect(screen.getByLabelText("All 3")).toBeChecked();
      expect(document.activeElement).toHaveTextContent("Part 2");
    });

    it("asks for the chapters again when the server was away", async () => {
      let calls = 0;
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => {
          calls += 1;
          if (calls === 1) {
            throw new TypeError("Failed to fetch");
          }
          return jsonResponse({ ...chapters, total: 3, matched: 3, items: [item(1, "ready")] });
        }),
      );
      render(<Screen job={broken} />);
      expect(await screen.findByText("Could not load the chapters.")).toBeInTheDocument();
      expect(await screen.findByText("Part 1", undefined, { timeout: 4000 })).toBeInTheDocument();
      expect(screen.queryByText("Could not load the chapters.")).toBeNull();
    });

    it("loads a file again after it could not be played, and plays the joined track", async () => {
      const user = userEvent.setup();
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) =>
          url.includes("m4b")
            ? jsonResponse({ status: "none", progress: 0 })
            : jsonResponse({ ...chapters, total: 3, matched: 3, items: [item(1, "ready")] }),
        ),
      );
      vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
      const load = vi.spyOn(HTMLMediaElement.prototype, "load").mockReturnValue(undefined);
      render(
        <Screen job={{ ...broken, status: "completed", chapters_failed: 0, chapters_ready: 3, audio_url: "/audio" }} />,
      );
      await user.click(await screen.findByRole("button", { name: "Play Part 1" }));
      fireEvent.error(screen.getByLabelText("Audiobook audio"));
      await user.click(screen.getByRole("button", { name: "Play Part 1" }));
      expect(load).toHaveBeenCalledOnce();
      expect(screen.queryByRole("alert")).toBeNull();
      await user.click(screen.getByRole("button", { name: "Play the long track" }));
      expect(screen.getByLabelText("Audiobook audio")).toHaveAttribute("src", "/audio");
    });
  });

  it("says when the server no longer has the job", () => {
    render(
      <Screen
        job={queuedJob({ status: "translating" })}
        pollError={new ApiError("INVALID_INPUT", "job not found", 404)}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("no longer on the server");
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  describe("without chapters", () => {
    const failed = queuedJob({
      status: "failed",
      stage: "failed",
      error_stage: "generating_audio",
      error_type: "PROVIDER_RATE_LIMIT",
      message: "Too many requests",
    });

    it("explains a failure, names the step, and can try again", async () => {
      const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
        jsonResponse({ job_id: JOB_ID, status: "queued" }, 202),
      );
      vi.stubGlobal("fetch", fetchMock);
      const user = userEvent.setup();
      render(<Screen job={failed} />);
      const alert = screen.getByRole("alert");
      expect(alert).toHaveTextContent("The voice service is limiting free usage");
      expect(alert).toHaveTextContent("Stopped at “Narrate”");
      expect(alert).toHaveTextContent("PROVIDER_RATE_LIMIT: Too many requests");
      expect(screen.queryByRole("button", { name: "Finish with Edge" })).toBeNull();
      await user.click(screen.getByRole("button", { name: "Try again" }));
      expect(fetchMock.mock.calls[0][0]).toBe(`/api/jobs/${JOB_ID}/retry`);
    });

    it("offers Edge only for an engine failure, with the mix warning", async () => {
      const user = userEvent.setup();
      const onContinueWithEdge = vi.fn();
      const warning = "Later chapters use Edge. Finished chapters keep their original voice.";
      render(
        <Screen
          job={{ ...failed, continue_with_edge: true, tts_mix_warning: warning }}
          continueError="Edge is not available right now"
          onContinueWithEdge={onContinueWithEdge}
        />,
      );
      expect(within(screen.getAllByRole("alert")[0]).getByText(warning)).toBeInTheDocument();
      expect(screen.getByText("Edge is not available right now")).toHaveAttribute("role", "alert");
      await user.click(screen.getByRole("button", { name: "Finish with Edge" }));
      expect(onContinueWithEdge).toHaveBeenCalledOnce();
    });

    it("announces the step, not every part", () => {
      render(
        <Screen job={queuedJob({ status: "generating_audio", chunk_current: 3, chunk_total: 9 })} />,
      );
      expect(screen.getAllByRole("status").map((node) => node.textContent)).toEqual(["Narrate"]);
    });

    it("offers subtitles only when there are some", () => {
      const done = queuedJob({ status: "completed", audio_url: "/audio" });
      const view = render(<Screen job={done} />);
      expect(screen.queryByRole("link", { name: "Save subtitles" })).toBeNull();
      view.rerender(<Screen job={{ ...done, subtitles_url: "/subtitles" }} />);
      expect(screen.getByRole("link", { name: "Save subtitles" })).toHaveAttribute(
        "href",
        "/subtitles",
      );
    });
  });
});
