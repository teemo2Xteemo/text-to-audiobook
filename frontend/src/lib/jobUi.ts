import { AUTO_SOURCE_LANGUAGE, SPEED_MAX, SPEED_MIN } from "./constants";
import type { JobMode, JobStatus, JobStatusResponse, Voice } from "../api/types";

export function voicesForTarget(
  voices: readonly Voice[],
  targetLanguage: string,
  engine?: string,
): Voice[] {
  return voices.filter(
    (voice) => voice.language === targetLanguage && (!engine || voice.engine === engine),
  );
}

export function resolveSourceDefault(envSource: string, languages: readonly string[]): string {
  const value = envSource.trim() || AUTO_SOURCE_LANGUAGE;
  if (value === AUTO_SOURCE_LANGUAGE || languages.includes(value)) {
    return value;
  }
  return AUTO_SOURCE_LANGUAGE;
}

export function resolveTargetDefault(
  languages: readonly string[],
  envTarget: string | undefined,
): string {
  if (envTarget && languages.includes(envTarget)) {
    return envTarget;
  }
  return languages[0] ?? "";
}

export function playerSrc(apiBase: string, audioUrl: string): string {
  const base = apiBase.replace(/\/$/, "");
  if (audioUrl.startsWith("http://") || audioUrl.startsWith("https://")) {
    return audioUrl;
  }
  return `${base}${audioUrl}`;
}

export function isTerminalStatus(status: JobStatus): boolean {
  return status === "completed" || status === "failed";
}

export function canGenerate(input: {
  capabilitiesLoaded: boolean;
  targetLanguage: string;
  hasVoice: boolean;
  text: string;
  file: File | null;
  speed: number;
  requiresVoice?: boolean;
}): boolean {
  const needsVoice = input.requiresVoice !== false;
  if (!input.capabilitiesLoaded || !input.targetLanguage || (needsVoice && !input.hasVoice)) {
    return false;
  }
  if (!Number.isFinite(input.speed) || input.speed < SPEED_MIN || input.speed > SPEED_MAX) {
    return false;
  }
  const hasText = input.text.trim().length > 0;
  const hasFile = input.file !== null;
  return hasText !== hasFile;
}

/** What the job is doing now, in words a reader of stories would use. */
export function progressCopy(job: JobStatusResponse): string {
  const total = job.chapters_total ?? 0;
  switch (job.status) {
    case "queued":
      return "Waiting to start";
    case "parsing":
      return "Reading your story";
    case "translating":
      return job.mode === "narrate" ? "Preparing the text" : "Translating";
    case "preparing_tts":
      return "Preparing the narration";
    case "generating_audio": {
      const current = (job.chapters_ready ?? 0) + (job.chapters_failed ?? 0) + 1;
      return total > 1
        ? `Reading chapter ${Math.min(current, total)} of ${total} aloud`
        : "Reading aloud";
    }
    case "merging":
      return job.mode === "subtitle" ? "Writing the file" : "Joining the audio";
    case "completed":
      return "Ready";
    case "failed":
      return "Stopped";
  }
}

/** Counts behind the headline: finished chapters, the part in work and the attempt. */
export function progressDetail(job: JobStatusResponse): string {
  const ready = job.chapters_ready ?? 0;
  const details: string[] = [];
  if ((job.chapters_total ?? 0) > 1 && ready > 0) {
    details.push(`${countLabel(ready, "chapter")} ready to play`);
  }
  if (job.chunk_total > 0 && !isTerminalStatus(job.status) && job.status !== "merging") {
    details.push(`part ${job.chunk_current} of ${job.chunk_total}`);
  }
  if ((job.run_count ?? 0) > 1 && !isTerminalStatus(job.status)) {
    details.push(`attempt ${job.run_count}`);
  }
  return details.join(", ");
}

export function countLabel(count: number, noun: string): string {
  return `${count.toLocaleString("en")} ${noun}${count === 1 ? "" : "s"}`;
}

/** One line about a job for the list on the start page. */
export function jobSummary(job: JobStatusResponse): string {
  const total = job.chapters_total ?? 0;
  const ready = job.chapters_ready ?? 0;
  if (job.status === "completed") {
    return total > 1 ? `Ready, ${countLabel(total, "chapter")}` : "Ready";
  }
  if (job.status === "failed") {
    return total > 1 ? `Stopped, ${ready} of ${total} chapters ready` : "Stopped";
  }
  return total > 1 ? `Being made, ${ready} of ${total} chapters ready` : "Being made";
}

export function formatBytes(size: number): string {
  if (!Number.isFinite(size) || size < 0) {
    return "0 B";
  }
  if (size < 1024) {
    return `${Math.round(size)} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  if (size < 1024 * 1024 * 1024) {
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  }
  return `${(size / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatClock(durationMs: number): string {
  const total = Math.max(0, Math.round(durationMs / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = (total % 60).toString().padStart(2, "0");
  return hours > 0
    ? `${hours}:${minutes.toString().padStart(2, "0")}:${seconds}`
    : `${minutes}:${seconds}`;
}

export function languageLabel(code: string): string {
  if (code === AUTO_SOURCE_LANGUAGE) {
    return "Auto";
  }
  try {
    const name = new Intl.DisplayNames(["en"], { type: "language" }).of(code);
    return name ? `${name} (${code})` : code;
  } catch {
    return code;
  }
}

export function languageDisplayName(code: string): string {
  if (code === AUTO_SOURCE_LANGUAGE) {
    return "Auto-detect";
  }
  try {
    const name = new Intl.DisplayNames(["en"], { type: "language" }).of(code);
    return name || code;
  } catch {
    return code;
  }
}

/** Short name for a voice, and what the provider says about it. */
export function voiceDisplayParts(voice: Voice): { title: string; subtitle: string } {
  const title = voice.label
    .replace(/^Microsoft\s+/i, "")
    .replace(/\s+Online\s+\(Natural\).*$/i, "")
    .trim();
  const gender = voice.gender ? voice.gender[0].toUpperCase() + voice.gender.slice(1) : "";
  return {
    title: title || voice.label || voice.id,
    subtitle: [gender, voice.description ?? ""].filter(Boolean).join(", "),
  };
}

const SRT_TIMECODE_LINE_RE =
  /^\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}.*$/;
const SRT_INDEX_LINE_RE = /^\s*\d+\s*$/;
const SRT_HTML_TAG_RE = /<\/?[a-zA-Z][^>]*>/g;
const SRT_ASS_TAG_RE = /\{[^}]*\}/g;
const SRT_SOUND_EFFECT_RE = /^\s*(?:\[[^\]]+\]|\([^)]+\)|[♪♫][^♪♫]*[♪♫]|\*+[^*]+\*+)\s*$/;
const SRT_INLINE_SOUND_EFFECT_RE =
  /\[(?:Music|Applause|Laughter|Sighs|Gasps|Cheering|Groans|Crying)\]|\((?:applause|cheering|laughter|sighs|music)\)|[♪♫]/gi;

function isSrtCueBlock(block: string): boolean {
  const lines = block
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  if (lines.length === 0) {
    return false;
  }
  if (SRT_TIMECODE_LINE_RE.test(lines[0])) {
    return true;
  }
  return (
    lines.length >= 2 &&
    SRT_INDEX_LINE_RE.test(lines[0]) &&
    SRT_TIMECODE_LINE_RE.test(lines[1])
  );
}

function isSrtDocument(blocks: string[]): boolean {
  const nonEmpty = blocks.map((b) => b.trim()).filter(Boolean);
  if (nonEmpty.length === 0) {
    return false;
  }
  const first = nonEmpty[0].replace(/^\ufeff/, "");
  const firstLines = first
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
  if (firstLines.length > 0 && firstLines[0].toUpperCase().startsWith("WEBVTT")) {
    const remaining = firstLines.slice(1).join("\n");
    if (remaining && isSrtCueBlock(remaining)) {
      return true;
    }
    return nonEmpty.length >= 2 && isSrtCueBlock(nonEmpty[1]);
  }
  return isSrtCueBlock(first);
}

export type SubtitleDocumentFormat = "srt" | "vtt" | "ass";

/** Content sniff matching the backend. Plain text returns null. */
export function detectSubtitleFormat(text: string): SubtitleDocumentFormat | null {
  const normalized = text.replace(/^\uFEFF/, "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const lines = normalized.split("\n");
  let hasSection = false;
  let hasDialogue = false;
  for (const line of lines) {
    const stripped = line.trim().toLowerCase();
    if (stripped === "[script info]" || stripped === "[events]") {
      hasSection = true;
    }
    if (stripped.startsWith("dialogue:")) {
      hasDialogue = true;
    }
    if (hasSection && hasDialogue) {
      return "ass";
    }
  }
  const first = lines.map((line) => line.trim()).find((line) => line.length > 0) ?? "";
  if (first.toUpperCase().startsWith("WEBVTT")) {
    return "vtt";
  }
  if (isSrtContent(normalized)) {
    return "srt";
  }
  return null;
}

export function isSrtContent(text: string): boolean {
  if (!text.trim()) {
    return false;
  }
  const normalized = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const blocks = normalized.split(/\n{2,}/);
  return isSrtDocument(blocks);
}

export function stripSrtToText(raw: string): string {
  const normalized = raw.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const blocks = normalized.split(/\n{2,}/);
  if (!isSrtDocument(blocks)) {
    return raw;
  }

  const cleanedBlocks: string[] = [];

  for (const block of blocks) {
    const rawLines = block.split("\n");
    const cueLines: string[] = [];
    let i = 0;
    while (i < rawLines.length) {
      const line = rawLines[i].trim();
      if (!line || line.toUpperCase() === "WEBVTT") {
        i++;
        continue;
      }
      if (SRT_INDEX_LINE_RE.test(line)) {
        let nextIdx = i + 1;
        while (nextIdx < rawLines.length && !rawLines[nextIdx].trim()) {
          nextIdx++;
        }
        if (nextIdx < rawLines.length && SRT_TIMECODE_LINE_RE.test(rawLines[nextIdx].trim())) {
          i = nextIdx;
          continue;
        }
      }
      if (SRT_TIMECODE_LINE_RE.test(line)) {
        i++;
        continue;
      }
      if (SRT_SOUND_EFFECT_RE.test(line)) {
        i++;
        continue;
      }
      const cleaned = line
        .replace(/[\u200b\u200c\u200d\u2060\ufeff\u00ad\u200e\u200f]/g, "")
        .replace(SRT_HTML_TAG_RE, "")
        .replace(SRT_ASS_TAG_RE, "")
        .replace(SRT_INLINE_SOUND_EFFECT_RE, "")
        .replace(/^\s*[-–—]\s*/, "")
        .replace(/\s+[-–—]\s*/g, " ")
        .replace(/\s+/g, " ")
        .trim();
      if (cleaned) {
        cueLines.push(cleaned);
      }
      i++;
    }

    if (cueLines.length > 0) {
      const blockText = cueLines.join(" ");
      const merged =
        cleanedBlocks.length > 0
          ? mergeRollingCue(cleanedBlocks[cleanedBlocks.length - 1], blockText)
          : null;
      if (merged === null) {
        cleanedBlocks.push(blockText);
      } else {
        cleanedBlocks[cleanedBlocks.length - 1] = merged;
      }
    }
  }

  return cleanedBlocks.join("\n\n").trim();
}

const MIN_ROLLING_OVERLAP_WORDS = 2;

// Mirrors backend parse._merge_rolling_cue: collapse progressive/rolling captions.
function mergeRollingCue(previous: string, current: string): string | null {
  const prevWords = previous.split(/\s+/);
  const curWords = current.split(/\s+/);
  const sameWords = (a: string[], b: string[]) =>
    a.length === b.length && a.every((word, idx) => word === b[idx]);
  if (sameWords(curWords.slice(0, prevWords.length), prevWords)) {
    return current;
  }
  if (
    curWords.length >= MIN_ROLLING_OVERLAP_WORDS &&
    curWords.length <= prevWords.length &&
    sameWords(prevWords.slice(-curWords.length), curWords)
  ) {
    return previous;
  }
  for (
    let overlap = Math.min(prevWords.length, curWords.length) - 1;
    overlap >= MIN_ROLLING_OVERLAP_WORDS;
    overlap--
  ) {
    if (sameWords(prevWords.slice(-overlap), curWords.slice(0, overlap))) {
      return [...prevWords, ...curWords.slice(overlap)].join(" ");
    }
  }
  return null;
}

const STAGE_ORDER: readonly JobStatus[] = [
  "queued",
  "parsing",
  "translating",
  "preparing_tts",
  "generating_audio",
  "merging",
  "completed",
];

export type PipelineStep = { label: string; stages: readonly JobStatus[] };

export function pipelineStepsForMode(mode?: JobMode): readonly PipelineStep[] {
  if (mode === "subtitle") {
    return [
      { label: "Read story", stages: ["parsing"] },
      { label: "Translate", stages: ["translating"] },
      { label: "Write file", stages: ["merging"] },
    ];
  }
  return [
    { label: "Read story", stages: ["parsing"] },
    { label: mode === "narrate" ? "Prepare text" : "Translate", stages: ["translating"] },
    { label: "Narrate", stages: ["preparing_tts", "generating_audio"] },
    { label: "Join audio", stages: ["merging"] },
  ];
}

export type StepVisualState = "done" | "active" | "upcoming" | "error";

export function stepVisualState(job: JobStatusResponse, step: PipelineStep): StepVisualState {
  if (job.status === "completed") {
    return "done";
  }
  const failed = job.status === "failed";
  const current = STAGE_ORDER.indexOf(failed ? (job.error_stage ?? "queued") : job.status);
  const positions = step.stages.map((stage) => STAGE_ORDER.indexOf(stage));
  if (positions.includes(current)) {
    return failed ? "error" : "active";
  }
  return Math.max(...positions) < current ? "done" : "upcoming";
}

export function computeProgressPercent(
  status: JobStatus,
  chunkCurrent: number,
  chunkTotal: number,
): number {
  const ratio =
    chunkTotal > 0 ? Math.min(1, Math.max(0, chunkCurrent / chunkTotal)) : 0;
  switch (status) {
    case "queued":
      return 0;
    case "parsing":
      return 14;
    case "translating":
      return Math.round(18 + ratio * 34);
    case "preparing_tts":
      return 56;
    case "generating_audio":
      return Math.round(60 + ratio * 30);
    case "merging":
      return 94;
    case "completed":
      return 100;
    case "failed":
      return chunkTotal > 0 ? Math.max(10, Math.round(ratio * 85)) : 10;
  }
}

export type FriendlyErrorResult = {
  summary: string;
  details?: string;
};

const NORMALIZATION_FAILED_SUMMARY =
  "Spelling out numbers and dates failed. Please try again or turn it off.";

// Chunk size is the system's choice, so "check your text" would send the user the wrong way.
const TTS_REJECTED_SUMMARY =
  "The voice engine rejected part of the text. Try a different voice or engine.";

const ERROR_SUMMARY_MAP: Record<string, string> = {
  PROVIDER_CONFIGURATION_ERROR:
    "Service configuration issue. The service encountered a configuration error.",
  UNSUPPORTED_LANGUAGE: "This language or voice is currently not supported.",
  TIMEOUT: "The request timed out. Please try again with shorter text.",
  PROVIDER_RATE_LIMIT:
    "The voice service is limiting free usage right now. Try again later or switch to Edge.",
  TTS_FAILED: "Speech synthesis failed. Please try again or choose a different voice.",
  TRANSLATION_FAILED: "Translation failed. Please try again or select a different engine.",
  INVALID_INPUT: "The provided input is invalid. Please check your text or file.",
  STORAGE_FAILED: "Failed to store or retrieve audio file.",
};

const REQUEST_LIMIT_SUMMARY = "Too many requests. Please wait a minute and try again.";

export function friendlyError(
  errorType: string | null | undefined,
  message: string | null | undefined,
): FriendlyErrorResult {
  const normType = (errorType ?? "").trim();
  const normMessage = (message ?? "").trim();

  // Normalization reuses TRANSLATION_FAILED (fixed error codes); its message names the step.
  const isNormalization =
    normType === "TRANSLATION_FAILED" && normMessage.startsWith("text normalization");
  const isTtsRejection =
    normType === "INVALID_INPUT" && normMessage.startsWith("tts provider rejected");
  // Our own request limit, not the voice service's.
  const isRequestLimit =
    normType === "PROVIDER_RATE_LIMIT" && /^Too many (new jobs|preview requests)/.test(normMessage);
  const summary =
    (isRequestLimit && REQUEST_LIMIT_SUMMARY) ||
    (isNormalization && NORMALIZATION_FAILED_SUMMARY) ||
    (isTtsRejection && TTS_REJECTED_SUMMARY) ||
    ERROR_SUMMARY_MAP[normType] ||
    "An unexpected error occurred while processing the request.";

  let details: string | undefined;
  if (normType && normMessage) {
    details = `${normType}: ${normMessage}`;
  } else if (normType) {
    details = normType;
  } else if (normMessage) {
    details = normMessage;
  }

  return { summary, details };
}

export function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return "0s";
  }
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) {
    return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
  }
  if (minutes > 0) {
    return secs > 0 ? `${minutes}m ${secs}s` : `${minutes}m`;
  }
  return `${secs}s`;
}
