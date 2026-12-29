import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JOB_ID, jsonResponse } from "../test/fixtures";
import { M4bExport } from "./M4bExport";

const state = (status: string, extra: object = {}) => ({
  job_id: JOB_ID,
  status,
  progress: 0,
  message: null,
  download_url: null,
  ...extra,
});

function stub(gets: object[], post: Response = jsonResponse(state("building"), 202)) {
  let last = gets[0];
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      return post;
    }
    last = gets.shift() ?? last;
    return jsonResponse(last);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("M4bExport", () => {
  it("builds, shows progress, and ends with a download link", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const url = `/api/jobs/${JOB_ID}/m4b/file`;
    stub([
      state("absent"),
      state("building", { progress: 0.34 }),
      state("ready", { progress: 1, download_url: url }),
    ]);
    render(<M4bExport jobId={JOB_ID} revision={0} />);
    await user.click(await screen.findByRole("button", { name: "Build M4B" }));
    expect(await screen.findByText("M4B is waiting to start…")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });
    expect(await screen.findByText("Building M4B… 34%")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });
    expect(await screen.findByRole("link", { name: "Download M4B" })).toHaveAttribute("href", url);
  });

  it("offers a rebuild when a chapter changed, and keeps the old file", async () => {
    stub([state("stale", { download_url: "/old" })]);
    render(<M4bExport jobId={JOB_ID} revision={0} />);
    expect(await screen.findByRole("button", { name: "Rebuild M4B" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Download old M4B" })).toBeInTheDocument();
  });

  it("shows why a build failed", async () => {
    stub([state("failed", { message: "ffmpeg failed" })]);
    render(<M4bExport jobId={JOB_ID} revision={0} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("ffmpeg failed");
    expect(screen.getByRole("button", { name: "Build M4B" })).toBeInTheDocument();
  });

  it("reads the state again when the chapters change", async () => {
    const fetchMock = stub([state("ready", { download_url: "/f" }), state("stale")]);
    const view = render(<M4bExport jobId={JOB_ID} revision={0} />);
    await screen.findByRole("link", { name: "Download M4B" });
    view.rerender(<M4bExport jobId={JOB_ID} revision={1} />);
    expect(await screen.findByRole("button", { name: "Rebuild M4B" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
