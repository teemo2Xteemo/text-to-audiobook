import { toApiError } from "../api/client";
import { MAX_RETRY_INTERVAL_MS, POLL_INTERVAL_MS } from "./constants";

/** The server may answer again later: it is offline, busy or restarting. */
export function isTransientError(error: unknown): boolean {
  const { status } = toApiError(error);
  return status === 0 || status === 408 || status === 429 || status >= 500;
}

/** Wait longer after each failure in a row, up to a limit. */
export function retryDelayMs(failures: number): number {
  return Math.min(MAX_RETRY_INTERVAL_MS, POLL_INTERVAL_MS * 2 ** Math.max(0, failures - 1));
}
