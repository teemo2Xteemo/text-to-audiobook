import { useEffect, useState } from "react";

import { getCapabilities, toApiError } from "../api/client";
import { ApiError, type Capabilities } from "../api/types";
import { isTransientError, retryDelayMs } from "../lib/retry";

export type AsyncView<T> =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "success"; data: T }
  | { status: "error"; error: ApiError };

export function useCapabilities(): AsyncView<Capabilities> {
  const [view, setView] = useState<AsyncView<Capabilities>>({ status: "idle" });

  const [failures, setFailures] = useState(0);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      if (failures === 0) {
        setView({ status: "loading" });
      }
      try {
        const data = await getCapabilities();
        if (!cancelled) {
          setView({ status: "success", data });
        }
      } catch (error) {
        if (cancelled) {
          return;
        }
        // Keep the message on screen while the next attempts run.
        setView({ status: "error", error: toApiError(error) });
        if (isTransientError(error)) {
          timer = window.setTimeout(
            () => setFailures((count) => count + 1),
            retryDelayMs(failures + 1),
          );
        }
      }
    }
    let timer: number | undefined;
    void load();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [failures]);

  return view;
}
