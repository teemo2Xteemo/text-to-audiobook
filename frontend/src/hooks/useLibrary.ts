import { useCallback, useState } from "react";

import { LIBRARY_LIMIT } from "../lib/constants";
import { readLibrary, UNNAMED, writeLibrary, type LibraryEntry } from "../lib/library";

/** The audiobooks made in this browser, newest first. */
export function useLibrary() {
  const [entries, setEntries] = useState<LibraryEntry[]>(readLibrary);

  const update = useCallback((change: (current: LibraryEntry[]) => LibraryEntry[]) => {
    // Read again, because another tab may have added a job.
    const next = change(readLibrary()).slice(0, LIBRARY_LIMIT);
    writeLibrary(next);
    setEntries(next);
  }, []);

  /** Keeps the name and time of a job that is already in the list. */
  const add = useCallback(
    (id: string, name: string = UNNAMED) =>
      update((current) =>
        current.some((entry) => entry.id === id)
          ? current
          : [{ id, name, createdAt: new Date().toISOString() }, ...current],
      ),
    [update],
  );

  const remove = useCallback(
    (id: string) => update((current) => current.filter((entry) => entry.id !== id)),
    [update],
  );

  return { entries, add, remove };
}
