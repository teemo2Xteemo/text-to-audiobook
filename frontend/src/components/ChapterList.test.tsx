import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JOB_ID, jsonResponse, queuedJob } from "../test/fixtures";
import { ChapterList } from "./ChapterList";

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

describe("ChapterList", () => {
  it("hides the list when the book is a single chapter", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const { container } = render(
      <ChapterList job={queuedJob({ chapters_total: 1, chapters_ready: 0 })} />,
    );
    expect(container).toBeEmptyDOMElement();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("lists ready chapters, labels a partial zip, and refetches only when counts change", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(jsonResponse(chapters)));
    vi.stubGlobal("fetch", fetchMock);
    const job = queuedJob({
      status: "generating_audio",
      stage: "generating_audio",
      chapters_total: 800,
      chapters_ready: 412,
      chapters_failed: 1,
      chapters_url: `/api/jobs/${JOB_ID}/chapters`,
      zip_url: `/api/jobs/${JOB_ID}/chapters.zip`,
    });
    const view = render(<ChapterList job={job} />);
    expect(await screen.findByText("Chương 1 Thiếu niên")).toBeInTheDocument();
    expect(screen.getByText("ready · fish")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Download ready chapters \(412\/800\) as ZIP/ })).toHaveAttribute(
      "href",
      `/api/jobs/${JOB_ID}/chapters.zip`,
    );
    const download = screen.getByRole("link", { name: /^Download Chương 1/ });
    expect(download).toHaveAttribute("href", `/api/jobs/${JOB_ID}/chapters/1/audio?download=1`);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    view.rerender(
      <ChapterList
        job={{ ...job, chunk_current: job.chunk_current + 1 }}
      />,
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);

    view.rerender(<ChapterList job={{ ...job, chapters_ready: 413 }} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("heading", { name: /413/ })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Play / }));
    expect(screen.getByLabelText("Chapter audio")).toHaveAttribute(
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
      render(<ChapterList job={failedJob()} onChaptersChanged={onChaptersChanged} />);
      expect(await screen.findByText("tts failed")).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Retry chapter 2" }));
      expect(posts).toEqual([
        {
          url: `/api/jobs/${JOB_ID}/chapters/2/retry`,
          body: { force: false, stages: ["tts"] },
        },
      ]);
      expect(await screen.findByText("generating")).toBeInTheDocument();
      expect(screen.queryByText("tts failed")).not.toBeInTheDocument();
      expect(onChaptersChanged).not.toHaveBeenCalled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      expect(await screen.findByText("ready")).toBeInTheDocument();
      expect(onChaptersChanged).toHaveBeenCalled();
    });

    it("reads a ready chapter again with force, only when the job has ended", async () => {
      const user = userEvent.setup();
      const posts = stubChapters([page(failedItem)]);
      const view = render(<ChapterList job={{ ...failedJob(), status: "generating_audio" }} />);
      await screen.findByText("Chương 1 Thiếu niên");
      expect(screen.queryByRole("button", { name: /Regenerate/ })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Retry/ })).not.toBeInTheDocument();

      view.rerender(<ChapterList job={failedJob()} />);
      await user.click(screen.getByRole("button", { name: "Regenerate chapter 1" }));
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
      render(<ChapterList job={failedJob()} />);
      await user.click(await screen.findByRole("button", { name: "Retry merge chapter 2" }));
      expect(posts[0].body).toEqual({ force: false, stages: ["tts"] });
    });

    it("retries every unfinished chapter through the job", async () => {
      const user = userEvent.setup();
      const onChaptersChanged = vi.fn();
      const posts = stubChapters([page(failedItem)]);
      render(<ChapterList job={failedJob()} onChaptersChanged={onChaptersChanged} />);
      await user.click(await screen.findByRole("button", { name: "Retry unfinished chapters" }));
      expect(posts[0].url).toBe(`/api/jobs/${JOB_ID}/retry`);
      await waitFor(() => expect(onChaptersChanged).toHaveBeenCalled());
    });

    it("plays the new file after a chapter was read again", async () => {
      stubChapters([page({ ...chapters.items[0], ordinal: 2, generation: 3 })]);
      render(<ChapterList job={failedJob()} />);
      const links = await screen.findAllByRole("link", { name: /^Download Chương/ });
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
      <ChapterList
        job={queuedJob({ chapters_total: 800, chapters_ready: 412, chapters_url: "/chapters" })}
      />,
    );
    await user.click(await screen.findByRole("button", { name: "Play Chương 1 Thiếu niên" }));
    expect(play).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Chapter audio")).toHaveAttribute(
      "src",
      expect.stringContaining("/chapters/1/audio"),
    );
    expect(screen.getByRole("link", { name: "Download Chương 1 Thiếu niên" })).toBeInTheDocument();
  });
});
