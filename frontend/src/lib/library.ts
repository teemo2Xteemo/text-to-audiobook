import { LIBRARY_LIMIT, LIBRARY_STORAGE_KEY } from "./constants";

/** An audiobook this browser knows about. Its status lives on the server. */
export type LibraryEntry = { id: string; name: string; createdAt: string };

function isEntry(value: unknown): value is LibraryEntry {
  const entry = value as Partial<LibraryEntry> | null;
  return (
    typeof entry?.id === "string" &&
    typeof entry.name === "string" &&
    typeof entry.createdAt === "string"
  );
}

export function readLibrary(): LibraryEntry[] {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(LIBRARY_STORAGE_KEY) ?? "[]");
    return Array.isArray(parsed) ? parsed.filter(isEntry).slice(0, LIBRARY_LIMIT) : [];
  } catch {
    return [];
  }
}

export function writeLibrary(entries: readonly LibraryEntry[]): void {
  try {
    localStorage.setItem(LIBRARY_STORAGE_KEY, JSON.stringify(entries));
  } catch {
    // Ignore restricted localStorage access
  }
}

const NAME_MAX_CHARS = 48;

/** The API does not return a file name, so the browser keeps one. */
export function storyName(input: { file?: File; text?: string }): string {
  if (input.file) {
    return input.file.name;
  }
  const line = (input.text ?? "")
    .split("\n")
    .map((part) => part.trim())
    .find((part) => /\p{L}/u.test(part));
  if (!line) {
    return UNNAMED;
  }
  const chars = Array.from(line);
  return chars.length > NAME_MAX_CHARS
    ? `${chars.slice(0, NAME_MAX_CHARS).join("").trimEnd()}…`
    : line;
}

export const UNNAMED = "Untitled audiobook";
