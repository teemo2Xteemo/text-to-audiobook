import { useEffect, useState } from "react";

import { analyze, toApiError } from "../api/client";
import type { AnalyzeResponse } from "../api/types";
import { detectSubtitleFormat, type SubtitleDocumentFormat } from "../lib/jobUi";

const SAMPLE_BYTES = 65_536;
const TYPING_PAUSE_MS = 400;

function readFileSample(file: File): Promise<string> {
  const blob = file.slice(0, SAMPLE_BYTES);
  if (typeof blob.text === "function") {
    return blob.text();
  }
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
    reader.onerror = () => resolve("");
    reader.readAsText(blob);
  });
}

/** The subtitle format of the story, or null for plain text. */
export function useSubtitleFormat(text: string, file: File | null): SubtitleDocumentFormat | null {
  const [format, setFormat] = useState<SubtitleDocumentFormat | null>(null);
  useEffect(() => {
    let cancelled = false;
    void (file ? readFileSample(file) : Promise.resolve(text)).then((sample) => {
      if (!cancelled) {
        setFormat(detectSubtitleFormat(sample));
      }
    });
    return () => {
      cancelled = true;
    };
  }, [file, text]);
  return format;
}

/** Language, chapters and length of the story, read by the server. */
export function useStoryAnalysis(text: string, file: File | null, tooLarge: boolean) {
  const [analysis, setAnalysis] = useState<AnalyzeResponse | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const trimmed = text.trim();
    if (!file && (!trimmed || tooLarge)) {
      setAnalysis(null);
      setError(null);
      setAnalyzing(false);
      return;
    }
    let active = true;
    async function run() {
      try {
        const result = await analyze(file ? { file } : { text: trimmed });
        if (active) {
          setAnalysis(result);
          setError(null);
        }
      } catch (cause) {
        if (active) {
          // An old result would describe another text.
          setAnalysis(null);
          setError(toApiError(cause).message);
        }
      } finally {
        if (active) {
          setAnalyzing(false);
        }
      }
    }
    setAnalyzing(true);
    const timer = window.setTimeout(() => void run(), file ? 0 : TYPING_PAUSE_MS);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [text, file, tooLarge]);

  return { analysis, analyzing, error };
}
