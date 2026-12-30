import { describe, expect, it } from "vitest";

import type { Voice } from "../api/types";
import { queuedJob } from "../test/fixtures";
import {
  canGenerate,
  computeProgressPercent,
  detectSubtitleFormat,
  formatDuration,
  friendlyError,
  isSrtContent,
  playerSrc,
  jobSummary,
  pipelineStepsForMode,
  progressCopy,
  progressDetail,
  resolveSourceDefault,
  resolveTargetDefault,
  stepVisualState,
  stripSrtToText,
  voiceDisplayParts,
  voicesForTarget,
} from "./jobUi";

const voices: Voice[] = [
  { id: "fake-en", language: "en-US", label: "English A" },
  { id: "fake-ja", language: "ja-JP", label: "Japanese A" },
];

describe("jobUi", () => {
  it("filters voices by engine when given", () => {
    const vs: Voice[] = [
      { id: "a", language: "en-US", label: "A", engine: "edge" },
      { id: "fish:b", language: "en-US", label: "B", engine: "fish" },
    ];
    expect(voicesForTarget(vs, "en-US", "fish").map((v) => v.id)).toEqual(["fish:b"]);
    expect(voicesForTarget(vs, "en-US").map((v) => v.id)).toEqual(["a", "fish:b"]);
  });

  it("explains rate limits with an Edge hint", () => {
    expect(friendlyError("PROVIDER_RATE_LIMIT", "x").summary).toBe(
      "The voice service is limiting free usage right now. Try again later or switch to Edge.",
    );
  });

  it("does not blame the voice service for the app's own request limit", () => {
    expect(
      friendlyError("PROVIDER_RATE_LIMIT", "Too many new jobs, please try again in a minute").summary,
    ).toBe("Too many requests. Please wait a minute and try again.");
  });

  it("filters voices by target language", () => {
    expect(voicesForTarget(voices, "ja-JP").map((voice) => voice.id)).toEqual(["fake-ja"]);
    expect(voicesForTarget(voices, "en-US").map((voice) => voice.id)).toEqual(["fake-en"]);
  });

  it("uses auto as source default unless env matches a capability", () => {
    expect(resolveSourceDefault("auto", ["en-US", "ja-JP"])).toBe("auto");
    expect(resolveSourceDefault("en-US", ["en-US", "ja-JP"])).toBe("en-US");
    expect(resolveSourceDefault("xx-XX", ["en-US", "ja-JP"])).toBe("auto");
  });

  it("preselects env target only when present in capabilities", () => {
    expect(resolveTargetDefault(["en-US", "ja-JP"], "ja-JP")).toBe("ja-JP");
    expect(resolveTargetDefault(["en-US", "ja-JP"], "ko-KR")).toBe("en-US");
    expect(resolveTargetDefault(["en-US", "ja-JP"], undefined)).toBe("en-US");
  });

  it("builds a same-origin player URL from a relative audio_url", () => {
    expect(playerSrc("", `/api/jobs/abc/audio`)).toBe("/api/jobs/abc/audio");
    expect(playerSrc("http://127.0.0.1:8000", "/api/jobs/abc/audio")).toBe(
      "http://127.0.0.1:8000/api/jobs/abc/audio",
    );
  });

  it("says what the job does, with chapters and parts from the API", () => {
    const making = queuedJob({
      status: "generating_audio",
      chunk_current: 40,
      chunk_total: 80,
      chapters_total: 12,
      chapters_ready: 5,
      run_count: 2,
    });
    expect(progressCopy(making)).toBe("Reading chapter 6 of 12 aloud");
    expect(progressDetail(making)).toBe("5 chapters ready to play, part 40 of 80, attempt 2");
    expect(jobSummary(making)).toBe("Being made, 5 of 12 chapters ready");

    const single = queuedJob({ status: "translating", chunk_current: 12, chunk_total: 35 });
    expect(progressCopy(single)).toBe("Translating");
    expect(progressDetail(single)).toBe("part 12 of 35");
    expect(progressCopy({ ...single, mode: "narrate" })).toBe("Preparing the text");
    expect(progressCopy(queuedJob({ status: "merging", mode: "subtitle" }))).toBe(
      "Writing the file",
    );
    expect(jobSummary(queuedJob({ status: "failed", chapters_total: 3, chapters_ready: 1 }))).toBe(
      "Stopped, 1 of 3 chapters ready",
    );
  });

  it("shortens vendor voice labels and describes the voice", () => {
    const voice = { id: "x", language: "en-US", label: "Microsoft Ada Online (Natural) - English" };
    expect(voiceDisplayParts(voice)).toEqual({ title: "Ada", subtitle: "" });
    expect(voiceDisplayParts({ ...voice, gender: "male", description: "Calm" }).subtitle).toBe(
      "Male, Calm",
    );
  });

  it("detectSubtitleFormat recognises pasted srt, vtt and ass", () => {
    expect(detectSubtitleFormat("1\n00:00:01,000 --> 00:00:02,000\nHi")).toBe("srt");
    expect(detectSubtitleFormat("\uFEFFWEBVTT\r\n\r\n00:00:01.000 --> 00:00:02.000\r\nHi")).toBe(
      "vtt",
    );
    expect(
      detectSubtitleFormat("[Script Info]\n\n[Events]\nFormat: Text\nDialogue: 0,Hi"),
    ).toBe("ass");
    expect(detectSubtitleFormat("plain")).toBeNull();
  });

  it("requires exactly one of paste or file once a voice exists", () => {
    const base = {
      capabilitiesLoaded: true,
      targetLanguage: "ja-JP",
      hasVoice: true,
      text: "",
      file: null,
      speed: 1,
    };
    expect(canGenerate(base)).toBe(false);
    expect(canGenerate({ ...base, text: "Once upon a time" })).toBe(true);
    const file = new File(["story"], "story.txt", { type: "text/plain" });
    expect(canGenerate({ ...base, file })).toBe(true);
    expect(canGenerate({ ...base, text: "paste", file })).toBe(false);
  });

  it("rejects speed outside 0.5–2.0", () => {
    const ready = {
      capabilitiesLoaded: true,
      targetLanguage: "ja-JP",
      hasVoice: true,
      text: "Once upon a time",
      file: null,
      speed: 1,
    };
    expect(canGenerate(ready)).toBe(true);
    expect(canGenerate({ ...ready, speed: 0.5 })).toBe(true);
    expect(canGenerate({ ...ready, speed: 2 })).toBe(true);
    expect(canGenerate({ ...ready, speed: 0.49 })).toBe(false);
    expect(canGenerate({ ...ready, speed: 2.01 })).toBe(false);
    expect(canGenerate({ ...ready, speed: Number.NaN })).toBe(false);
  });

  it("detects and strips SRT subtitle blocks into clean narrative text", () => {
    const sampleSrt = [
      "1",
      "00:00:01,000 --> 00:00:04,000",
      "<i>Hello world,</i>",
      "this is line one.",
      "",
      "2",
      "00:00:05,000 --> 00:00:08,500",
      "Second subtitle block.",
    ].join("\n");

    expect(isSrtContent(sampleSrt)).toBe(true);
    expect(isSrtContent("Plain story paragraph without timecodes.")).toBe(false);
    expect(stripSrtToText(sampleSrt)).toBe(
      "Hello world, this is line one.\n\nSecond subtitle block.",
    );
  });

  it("does not detect or alter text quoting timecodes without SRT document structure", () => {
    const textWithQuote =
      "Chapter 1\nThe detective noticed 00:00:01,000 --> 00:00:03,000 on the tape.\nCase closed.";
    expect(isSrtContent(textWithQuote)).toBe(false);
    expect(stripSrtToText(textWithQuote)).toBe(textWithQuote);
  });

  it("strips a two-cue SRT to the same output as backend strip_srt", () => {
    const srt =
      "1\n00:00:01,000 --> 00:00:03,000\nHello world.\n\n2\n00:00:04,000 --> 00:00:06,000\nSecond line.";
    expect(isSrtContent(srt)).toBe(true);
    expect(stripSrtToText(srt)).toBe("Hello world.\n\nSecond line.");
  });

  it("collapses rolling captions matching backend strip_srt", () => {
    const srt = (...cues: string[]) =>
      cues
        .map((cue, idx) => `${idx + 1}\n00:00:0${idx + 1},000 --> 00:00:0${idx + 1},900\n${cue}`)
        .join("\n\n");
    expect(stripSrtToText(srt("Hello there", "Hello there my friend", "my friend how are you"))).toBe(
      "Hello there my friend how are you",
    );
    expect(stripSrtToText(srt("I saw you.", "you never listen."))).toBe(
      "I saw you.\n\nyou never listen.",
    );
    expect(stripSrtToText(srt("I saw you.", "you."))).toBe("I saw you.\n\nyou.");
    expect(stripSrtToText(srt("No.", "No.", "Fine.", "No."))).toBe("No.\n\nFine.\n\nNo.");
  });

  it("strips ASS tags and drops sound-effect cues matching backend strip_srt", () => {
    const srt = [
      "1",
      "00:00:01,000 --> 00:00:03,000",
      "{\\an8}Hello {\\b1}brave{\\b0} world!",
      "",
      "2",
      "00:00:04,000 --> 00:00:06,000",
      "[Music]",
      "",
      "3",
      "00:00:07,000 --> 00:00:09,000",
      "♪ Uplifting intro ♪",
      "",
      "4",
      "00:00:10,000 --> 00:00:12,000",
      "Welcome to the show. (applause)",
    ].join("\n");

    expect(stripSrtToText(srt)).toBe("Hello brave world!\n\nWelcome to the show.");
  });

  it("returns empty string when SRT has only timestamps and indices without dialogue", () => {
    const metadataOnlySrt =
      "1\n00:00:01,000 --> 00:00:03,000\n\n2\n00:00:04,000 --> 00:00:06,000\n";
    expect(isSrtContent(metadataOnlySrt)).toBe(true);
    expect(stripSrtToText(metadataOnlySrt)).toBe("");
  });

  it("computes the progress percentage", () => {
    expect(computeProgressPercent("queued", 0, 0)).toBe(0);
    expect(computeProgressPercent("translating", 5, 10)).toBe(35);
    expect(computeProgressPercent("completed", 10, 10)).toBe(100);
  });

  it("marks steps as done, active, failed or still to come", () => {
    const states = (job: Parameters<typeof stepVisualState>[0]) =>
      pipelineStepsForMode(job.mode).map((step) => stepVisualState(job, step));
    expect(states(queuedJob())).toEqual(["upcoming", "upcoming", "upcoming", "upcoming"]);
    expect(states(queuedJob({ status: "preparing_tts" }))).toEqual([
      "done",
      "done",
      "active",
      "upcoming",
    ]);
    expect(states(queuedJob({ status: "failed", error_stage: "generating_audio" }))).toEqual([
      "done",
      "done",
      "error",
      "upcoming",
    ]);
    // An unknown stage blames no step.
    expect(states(queuedJob({ status: "failed" }))).not.toContain("error");
  });

  describe("friendlyError", () => {
    it("names text normalization when that step fails", () => {
      const err = friendlyError("TRANSLATION_FAILED", "text normalization output is empty");
      expect(err.summary).toMatch(/Spelling out numbers and dates failed/);
      expect(friendlyError("TRANSLATION_FAILED", "translation output is empty").summary).toMatch(
        /^Translation failed/,
      );
    });

    it("maps PROVIDER_CONFIGURATION_ERROR to friendly text", () => {
      const err = friendlyError("PROVIDER_CONFIGURATION_ERROR", "missing key");
      expect(err.summary).toContain("Service configuration issue");
      expect(err.details).toBe("PROVIDER_CONFIGURATION_ERROR: missing key");
    });

    it("maps domain error types to human-readable summaries", () => {
      expect(friendlyError("UNSUPPORTED_LANGUAGE", "").summary).toBe(
        "This language or voice is currently not supported.",
      );
      expect(friendlyError("TIMEOUT", "504 Gateway Timeout").summary).toBe(
        "The request timed out. Please try again with shorter text.",
      );
      expect(friendlyError("PROVIDER_RATE_LIMIT", null).summary).toBe(
        "The voice service is limiting free usage right now. Try again later or switch to Edge.",
      );
      expect(friendlyError("TTS_FAILED", "synth err").summary).toBe(
        "Speech synthesis failed. Please try again or choose a different voice.",
      );
      expect(friendlyError("TRANSLATION_FAILED", "engine err").summary).toBe(
        "Translation failed. Please try again or select a different engine.",
      );
      expect(friendlyError("INVALID_INPUT", "bad chars").summary).toBe(
        "The provided input is invalid. Please check your text or file.",
      );
      expect(
        friendlyError("INVALID_INPUT", "tts provider rejected the request (HTTP 413)").summary,
      ).toBe("The voice engine rejected part of the text. Try a different voice or engine.");
      expect(friendlyError("STORAGE_FAILED", "disk full").summary).toBe(
        "Failed to store or retrieve audio file.",
      );
    });

    it("handles fallback and missing errors gracefully", () => {
      const fallback = friendlyError("UNKNOWN_ERROR", "something broke");
      expect(fallback.summary).toBe("An unexpected error occurred while processing the request.");
      expect(fallback.details).toBe("UNKNOWN_ERROR: something broke");

      const empty = friendlyError(null, undefined);
      expect(empty.summary).toBe("An unexpected error occurred while processing the request.");
      expect(empty.details).toBeUndefined();
    });
  });

  describe("formatDuration", () => {
    it("formats seconds into human readable duration strings", () => {
      expect(formatDuration(0)).toBe("0s");
      expect(formatDuration(45)).toBe("45s");
      expect(formatDuration(90)).toBe("1m 30s");
      expect(formatDuration(120)).toBe("2m");
      expect(formatDuration(3665)).toBe("1h 1m");
    });
  });
});
