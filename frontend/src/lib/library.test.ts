import { afterEach, describe, expect, it } from "vitest";

import { LIBRARY_STORAGE_KEY } from "./constants";
import { readLibrary, storyName } from "./library";

afterEach(() => localStorage.clear());

describe("library", () => {
  it("names a job after its file or the first words of the text", () => {
    expect(storyName({ file: new File(["x"], "harbour.txt") })).toBe("harbour.txt");
    expect(storyName({ text: "\n1\n00:00:01,000 --> 00:00:02,000\nHello there\n" })).toBe(
      "Hello there",
    );
    expect(Array.from(storyName({ text: "风".repeat(500) }))).toHaveLength(49);
    expect(storyName({ text: "123" })).toBe("Untitled audiobook");
  });

  it("ignores broken storage", () => {
    localStorage.setItem(LIBRARY_STORAGE_KEY, "{");
    expect(readLibrary()).toEqual([]);
    localStorage.setItem(LIBRARY_STORAGE_KEY, JSON.stringify([null, { id: 1 }]));
    expect(readLibrary()).toEqual([]);
  });
});
