import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { capabilitiesFixture, jsonResponse } from "../test/fixtures";
import { useCapabilities } from "./useCapabilities";

describe("useCapabilities", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("loads by itself once the API is back", async () => {
    let up = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        if (!up) {
          throw new TypeError("network down");
        }
        return jsonResponse(capabilitiesFixture);
      }),
    );
    const hook = renderHook(() => useCapabilities());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(hook.result.current.status).toBe("error");

    up = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(hook.result.current.status).toBe("success");
  });
});
