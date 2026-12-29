import { useEffect, useMemo, useRef, useState, type DragEvent, type FormEvent } from "react";

import { analyze, previewTts, toApiError } from "../api/client";
import type {
  AnalyzeResponse,
  Capabilities,
  CreateJobInput,
  DocumentFormat,
  JobMode,
  OutputFormat,
  SrtTiming,
  Voice,
} from "../api/types";
import {
  ALLOWED_FILE_EXTENSIONS,
  AUTO_SOURCE_LANGUAGE,
  MAX_FILE_SIZE_BYTES,
  SPEED_DEFAULT,
  SPEED_MAX,
  SPEED_MIN,
  TTS_ENGINE_STORAGE_KEY,
} from "../lib/constants";
import { utf8ByteLength } from "../lib/bytes";
import { envDefaultSourceLanguage, envDefaultTargetLanguage } from "../lib/env";
import {
  canGenerate,
  detectSubtitleFormat,
  estimateTextMetrics,
  formatDuration,
  friendlyError,
  languageDisplayName,
  languageLabel,
  resolveSourceDefault,
  resolveTargetDefault,
  stripSrtToText,
  voiceDisplayParts,
  voicesForTarget,
} from "../lib/jobUi";
import { StudioSelect, type StudioSelectOption } from "./StudioSelect";

function readFileSample(file: File): Promise<string> {
  const blob = file.slice(0, 65_536);
  if (typeof blob.text === "function") {
    return blob.text();
  }
  if (typeof file.text === "function") {
    return file.text().then((value) => value.slice(0, 65_536));
  }
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
    reader.onerror = () => resolve("");
    reader.readAsText(blob);
  });
}

type JobFormProps = {
  capabilities: Capabilities;
  disabled: boolean;
  onSubmit: (input: CreateJobInput) => void;
  /** error_type of the last failed create request, if any. */
  createErrorType?: string | null;
  createErrorMessage?: string | null;
};

function readStoredEngine(): string {
  try {
    return localStorage.getItem(TTS_ENGINE_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

const SPEED_PRESETS = [0.75, 1.0, 1.25, 1.5] as const;

const SAMPLE_PREVIEWS: Record<string, string> = {
  vi: "Xin chào, đây là giọng đọc thử nghiệm cho sách nói của bạn.",
  en: "Hello, this is a sample preview of this voice for your audiobook.",
  ja: "こんにちは、これはオーディオブックの音声プレビューです。",
  zh: "你好，这是您的有声书语音试听示例。",
  ko: "안녕하세요, 오디오북 음성 미리듣기 샘플입니다.",
  fr: "Bonjour, ceci est un aperçu audio pour votre livre audio.",
  de: "Hallo, dies ist eine Hörprobe für Ihr Hörbuch.",
  es: "Hola, esta es una muestra de audio para su audiolibro.",
  ru: "Здравствуйте, это образец озвучивания для вашей аудиокниги.",
};

function getVoicePreviewSample(lang: string, fallbackText: string): string {
  const prefix = lang.split("-")[0]?.toLowerCase();
  return SAMPLE_PREVIEWS[prefix] || fallbackText || "Hello, this is a voice sample preview.";
}

const CHAPTER_PREVIEW_LIMIT = 50;

function chapterKindLabel(kind: string | undefined): string {
  switch (kind) {
    case "preface":
      return "Preface";
    case "volume":
      return "Volume";
    default:
      return "Chapter";
  }
}

function chapterTitle(title: string, kind: string | undefined): string {
  const trimmed = title.trim();
  if (trimmed) {
    return trimmed;
  }
  if (kind === "preface") {
    return "Preface";
  }
  return "Untitled";
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const kb = bytes / 1024;
  if (kb < 1024) {
    return `${kb.toFixed(1)} KB`;
  }
  return `${(kb / 1024).toFixed(2)} MB`;
}

export function JobForm({
  capabilities,
  disabled,
  onSubmit,
  createErrorType,
  createErrorMessage,
}: JobFormProps) {
  const [mode, setMode] = useState<JobMode>("translate");

  const narrateLanguages = useMemo(
    () =>
      capabilities.narrate_languages && capabilities.narrate_languages.length > 0
        ? capabilities.narrate_languages
        : capabilities.languages,
    [capabilities.narrate_languages, capabilities.languages],
  );

  const translateLanguages = capabilities.languages;

  const sourceDefault = resolveSourceDefault(
    envDefaultSourceLanguage(),
    capabilities.languages,
  );
  const targetDefault = resolveTargetDefault(capabilities.languages, envDefaultTargetLanguage());

  const defaultProfileId = useMemo(() => {
    const profiles = capabilities.translation_profiles ?? [];
    const def = profiles.find((p) => p.is_default);
    return def ? def.id : profiles[0]?.id ?? "";
  }, [capabilities.translation_profiles]);

  const [sourceLanguage, setSourceLanguage] = useState(sourceDefault);
  const [targetLanguage, setTargetLanguage] = useState(targetDefault);
  const [translationProfileId, setTranslationProfileId] = useState(defaultProfileId);
  const [voiceId, setVoiceId] = useState("");
  const [speed, setSpeed] = useState(SPEED_DEFAULT);
  const [outputFormat, setOutputFormat] = useState<OutputFormat>("mp3");
  const [outputDocumentFormat, setOutputDocumentFormat] = useState<DocumentFormat>("txt");
  const [detectedDocumentFormat, setDetectedDocumentFormat] = useState<DocumentFormat | null>(
    null,
  );
  const documentFormats: DocumentFormat[] = ["txt", "srt", "vtt", "ass"];
  const [srtTiming, setSrtTiming] = useState<SrtTiming>("continuous");
  const [normalizeText, setNormalizeText] = useState(false);
  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [uploadedDisplayName, setUploadedDisplayName] = useState<string | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [analysis, setAnalysis] = useState<AnalyzeResponse | null>(null);
  const [confirmedCandidate, setConfirmedCandidate] = useState<string | null>(null);
  const [isAnalyzing, setIsAnalyzing] = useState(false);
  const [analysisError, setAnalysisError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewPlaying, setPreviewPlaying] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const previewAudioRef = useRef<HTMLAudioElement | null>(null);

  function handleModeChange(nextMode: JobMode) {
    if (nextMode === mode) return;
    if (nextMode === "narrate") {
      if (sourceLanguage === AUTO_SOURCE_LANGUAGE || narrateLanguages.includes(sourceLanguage)) {
        // Retain sourceLanguage. Auto reads the text in the language it is written in.
      } else if (targetLanguage && narrateLanguages.includes(targetLanguage)) {
        setSourceLanguage(targetLanguage);
      } else {
        setSourceLanguage(narrateLanguages[0] ?? "");
      }
    } else {
      if (translateLanguages.includes(sourceLanguage)) {
        // Retain sourceLanguage
      } else {
        setSourceLanguage(sourceDefault);
      }
    }
    setMode(nextMode);
  }

  const engines = useMemo(() => capabilities.tts_engines ?? [], [capabilities.tts_engines]);
  const showEnginePicker = engines.length > 1;
  const defaultEngineId = engines[0]?.id ?? "";
  const [storedEngine, setStoredEngine] = useState(readStoredEngine);
  // Fall back to the default when the stored engine is gone or not configured.
  const ttsEngine =
    engines.find((e) => e.id === storedEngine && e.available)?.id ?? defaultEngineId;

  const engineLabel = engines.find((e) => e.id === ttsEngine)?.label;
  // The server names the failing engine. Errors about another engine or setting do not match.
  const selectedEngineFailed =
    createErrorType === "PROVIDER_CONFIGURATION_ERROR" &&
    Boolean(engineLabel && createErrorMessage?.startsWith(engineLabel));

  function handleEngineChange(next: string) {
    setStoredEngine(next);
    try {
      localStorage.setItem(TTS_ENGINE_STORAGE_KEY, next);
    } catch {
      // Ignore restricted localStorage access
    }
  }

  const activeVoiceLanguage =
    mode === "narrate"
      ? sourceLanguage === AUTO_SOURCE_LANGUAGE
        ? analysis?.language || AUTO_SOURCE_LANGUAGE
        : sourceLanguage
      : targetLanguage;
  const targetVoices = useMemo(
    () => voicesForTarget(capabilities.voices, activeVoiceLanguage, ttsEngine || undefined),
    [capabilities.voices, activeVoiceLanguage, ttsEngine],
  );

  const sourceOptions = useMemo<StudioSelectOption[]>(() => {
    const list = mode === "narrate" ? narrateLanguages : translateLanguages;
    return [
      {
        value: AUTO_SOURCE_LANGUAGE,
        label: languageLabel(AUTO_SOURCE_LANGUAGE),
        displayLabel: languageDisplayName(AUTO_SOURCE_LANGUAGE),
        badge: "AUTO",
      },
      ...list.map((code) => ({
        value: code,
        label: languageLabel(code),
        displayLabel: languageDisplayName(code),
        badge: code.toUpperCase(),
      })),
    ];
  }, [mode, narrateLanguages, translateLanguages]);

  const targetOptions = useMemo<StudioSelectOption[]>(
    () =>
      capabilities.languages.map((code) => ({
        value: code,
        label: languageLabel(code),
        displayLabel: languageDisplayName(code),
        badge: code.toUpperCase(),
      })),
    [capabilities.languages],
  );

  const voiceOptions = useMemo<StudioSelectOption[]>(
    () =>
      targetVoices.map((voice: Voice) => {
        const parts = voiceDisplayParts(voice.label, voice.id);
        return {
          value: voice.id,
          label: voice.label,
          displayLabel: parts.title,
          badge: voice.language.toUpperCase(),
          description: parts.subtitle,
        };
      }),
    [targetVoices],
  );

  const engineOptions = useMemo<StudioSelectOption[]>(
    () =>
      engines.map((e) => ({
        value: e.id,
        label: `${e.label} · ${e.cost_label}${e.available ? "" : " · Not configured"}`,
        displayLabel: e.label,
        badge: e.kind.toUpperCase(),
        description: e.available ? e.cost_label : `${e.cost_label} · Not configured`,
        disabled: !e.available,
      })),
    [engines],
  );

  const formatOptions = useMemo<StudioSelectOption[]>(
    () => [
      {
        value: "mp3",
        label: "mp3",
        displayLabel: "MP3 Audio",
        badge: "128 KBPS",
        description: "Standard stream",
      },
      {
        value: "wav",
        label: "wav",
        displayLabel: "WAV Lossless",
        badge: "PCM WAV",
        description: "Studio master",
      },
    ],
    [],
  );

  const profileOptions = useMemo<StudioSelectOption[]>(
    () =>
      (capabilities.translation_profiles ?? []).map((p) => ({
        value: p.id,
        label: p.label,
        displayLabel: p.label,
        badge: p.badge,
        description: p.description,
      })),
    [capabilities.translation_profiles],
  );

  const metrics = useMemo(() => estimateTextMetrics(text), [text]);
  const isSubtitleInput =
    metrics.isSrt ||
    /\.(srt|vtt)$/i.test(file?.name ?? "") ||
    detectedDocumentFormat === "srt" ||
    detectedDocumentFormat === "vtt";
  const assError =
    mode !== "subtitle" && (/\.ass$/i.test(file?.name ?? "") || detectedDocumentFormat === "ass")
      ? "ASS subtitles can only be used with Translate only. Switch the mode or upload .srt or .vtt."
      : null;
  const maxUploadBytes = capabilities.limits?.max_upload_bytes ?? MAX_FILE_SIZE_BYTES;
  const pasteByteLength = useMemo(() => {
    // UTF-8 is at most 3 bytes per UTF-16 code unit. Skip the scan while the
    // paste cannot reach the limit. Count code points only when it might.
    if (text.length * 3 <= maxUploadBytes) {
      return text.length;
    }
    return utf8ByteLength(text);
  }, [text, maxUploadBytes]);
  const pasteError =
    text.length > 0 && pasteByteLength > maxUploadBytes
      ? `Paste exceeds maximum allowed size of ${formatFileSize(maxUploadBytes)} (${formatFileSize(pasteByteLength)}).`
      : null;

  useEffect(() => {
    setTranslationProfileId((current) => {
      const profiles = capabilities.translation_profiles ?? [];
      if (current && profiles.some((p) => p.id === current)) {
        return current;
      }
      const def = profiles.find((p) => p.is_default);
      return def ? def.id : profiles[0]?.id ?? "";
    });
  }, [capabilities.translation_profiles]);

  useEffect(() => {
    let cancelled = false;
    async function sniff() {
      const sample = file ? await readFileSample(file) : text;
      const detected = detectSubtitleFormat(sample);
      if (!cancelled) {
        setDetectedDocumentFormat(detected);
      }
    }
    void sniff();
    return () => {
      cancelled = true;
    };
  }, [file, text]);

  useEffect(() => {
    setVoiceId((current) => {
      if (current && targetVoices.some((voice) => voice.id === current)) {
        return current;
      }
      return targetVoices[0]?.id ?? "";
    });
  }, [targetVoices]);

  useEffect(() => {
    function failAnalysis(error: unknown) {
      // An old result would describe another text.
      setAnalysis(null);
      setAnalysisError(toApiError(error).message);
      setIsAnalyzing(false);
    }

    if (file) {
      let active = true;
      setIsAnalyzing(true);
      analyze({ file })
        .then((res) => {
          if (active) {
            setAnalysis(res);
            setAnalysisError(null);
            setIsAnalyzing(false);
          }
        })
        .catch((error: unknown) => {
          if (active) {
            failAnalysis(error);
          }
        });
      return () => {
        active = false;
      };
    }

    const trimmed = text.trim();
    if (!trimmed || pasteByteLength > maxUploadBytes) {
      setAnalysis(null);
      setAnalysisError(null);
      setIsAnalyzing(false);
      return;
    }

    let active = true;
    const timer = setTimeout(() => {
      setIsAnalyzing(true);
      analyze({ text: trimmed })
        .then((res) => {
          if (active) {
            setAnalysis(res);
            setAnalysisError(null);
            setIsAnalyzing(false);
          }
        })
        .catch((error: unknown) => {
          if (active) {
            failAnalysis(error);
          }
        });
    }, 400);

    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [text, file, maxUploadBytes, pasteByteLength]);

  const targetForCheck = mode === "narrate" ? sourceLanguage : targetLanguage;
  const ready = canGenerate({
    capabilitiesLoaded: true,
    targetLanguage: targetForCheck,
    hasVoice: Boolean(voiceId),
    text,
    file,
    speed,
    requiresVoice: mode !== "subtitle",
  });

  function handleTextChange(value: string) {
    setText(value);
    if (value.trim()) {
      setFile(null);
      setUploadedDisplayName(null);
      setFileError(null);
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  }

  function handleCleanSrt() {
    if (!text.trim()) {
      return;
    }
    const cleaned = stripSrtToText(text);
    setText(cleaned);
  }

  function validateFile(candidate: File): string | null {
    const lowerName = candidate.name.toLowerCase();
    const isAllowedExt = ALLOWED_FILE_EXTENSIONS.some((ext) => lowerName.endsWith(ext));
    if (!isAllowedExt) {
      return "Only .txt, .srt, .vtt, and .ass files are supported.";
    }
    if (candidate.size > maxUploadBytes) {
      return `File exceeds maximum allowed size of ${formatFileSize(maxUploadBytes)} (${formatFileSize(candidate.size)}).`;
    }
    return null;
  }

  function handleFileChange(next: File | null) {
    if (!next) {
      setFile(null);
      setUploadedDisplayName(null);
      setFileError(null);
      return;
    }
    const err = validateFile(next);
    if (err) {
      setFile(null);
      setUploadedDisplayName(null);
      setFileError(err);
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
      return;
    }
    setFileError(null);
    setText("");
    setFile(next);
    setUploadedDisplayName(next.name);
  }

  function handleRemoveFile() {
    setFile(null);
    setUploadedDisplayName(null);
    setFileError(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  function handleDragOver(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    if (!disabled) {
      setDragActive(true);
    }
  }

  function handleDragLeave(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragActive(false);
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragActive(false);
    if (disabled) {
      return;
    }
    const dropped = event.dataTransfer.files?.[0] ?? null;
    if (dropped) {
      handleFileChange(dropped);
    }
  }

  async function handleListenPreview() {
    if (!voiceId || previewLoading || previewPlaying) {
      return;
    }
    const sample = (
      mode === "narrate"
        ? (text.trim() || analysis?.preview_lines?.join(" ") || getVoicePreviewSample(activeVoiceLanguage, "Audio preview"))
        : getVoicePreviewSample(targetLanguage, "Audio preview")
    ).slice(0, 200);

    setPreviewLoading(true);
    setPreviewError(null);
    try {
      const res = await previewTts({
        text: sample,
        voice: voiceId,
        speed,
        tts_engine: ttsEngine || undefined,
      });
      const dataUrl = `data:${res.mime_type};base64,${res.audio_base64}`;
      if (previewAudioRef.current) {
        // Loading a new source resets playbackRate to the default rate.
        previewAudioRef.current.defaultPlaybackRate = res.playback_rate ?? 1;
        previewAudioRef.current.src = dataUrl;
        previewAudioRef.current.playbackRate = res.playback_rate ?? 1;
        setPreviewPlaying(true);
        try {
          const playPromise = previewAudioRef.current.play?.();
          if (playPromise && typeof playPromise.catch === "function") {
            await playPromise.catch(() => setPreviewPlaying(false));
          }
        } catch {
          setPreviewPlaying(false);
        }
      }
    } catch (err) {
      setPreviewPlaying(false);
      const apiErr = toApiError(err);
      const { summary } = friendlyError(apiErr.error_type, apiErr.message);
      setPreviewError(summary);
    } finally {
      setPreviewLoading(false);
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!ready || disabled || pasteError || assError) {
      return;
    }
    const lockedFormat =
      mode === "subtitle" ? (detectedDocumentFormat ?? outputDocumentFormat) : undefined;
    const input: CreateJobInput = {
      source_language: sourceLanguage,
      target_language: mode === "narrate" ? sourceLanguage : targetLanguage,
      voice: mode === "subtitle" ? undefined : voiceId || undefined,
      speed,
      output_format: outputFormat,
      translation_profile_id:
        mode === "narrate" ? undefined : (translationProfileId || undefined),
      mode,
      ttsEngine:
        mode === "subtitle"
          ? undefined
          : ttsEngine && ttsEngine !== defaultEngineId
            ? ttsEngine
            : undefined,
      srt_timing: mode === "narrate" && isSubtitleInput ? srtTiming : undefined,
      normalize_text:
        mode === "narrate" && capabilities.text_normalization && normalizeText ? true : undefined,
      document_format: lockedFormat,
    };
    if (file) {
      input.file = file;
    } else {
      input.text = text;
    }
    onSubmit(input);
  }

  return (
    <form className="panel studio-form" onSubmit={handleSubmit}>
      <fieldset disabled={disabled}>
        <div className="panel-header">
          <div>
            <span className="section-eyebrow">Step 1 · Configure &amp; Input</span>
            <legend>Create job</legend>
          </div>
          <span className="capability-pill">
            {capabilities.languages.length} languages · {capabilities.voices.length} voices
          </span>
        </div>

        {/* Mode Toggle */}
        <div className="mode-toggle-container">
          <div className="mode-toggle-group" role="tablist" aria-label="Job mode">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "translate"}
              className={`mode-toggle-btn ${mode === "translate" ? "mode-toggle-btn-active" : ""}`}
              onClick={() => handleModeChange("translate")}
            >
              Translate
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "narrate"}
              className={`mode-toggle-btn ${mode === "narrate" ? "mode-toggle-btn-active" : ""}`}
              onClick={() => handleModeChange("narrate")}
            >
              <span>Narrate</span>
              <span className="mode-pill-free">No model cost</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "subtitle"}
              className={`mode-toggle-btn ${mode === "subtitle" ? "mode-toggle-btn-active" : ""}`}
              onClick={() => handleModeChange("subtitle")}
            >
              Translate only
            </button>
          </div>
        </div>

        {/* Same-language Translate suggestion banner */}
        {mode === "translate" &&
          sourceLanguage !== AUTO_SOURCE_LANGUAGE &&
          sourceLanguage === targetLanguage && (
            <div className="same-language-banner" role="status">
              <div className="same-language-info">
                <span className="same-language-icon" aria-hidden="true">
                  💡
                </span>
                <span>Same language — switch to Narrate directly?</span>
              </div>
              <button
                type="button"
                className="btn-ghost btn-xs switch-narrate-btn"
                onClick={() => handleModeChange("narrate")}
              >
                Switch to Narrate
              </button>
            </div>
          )}

        {/* Translation Route / Narration Language */}
        <div className="form-section">
          <div className="section-label-row">
            <span className="section-title">
              <svg
                className="icon-inline"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                aria-hidden="true"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  d="m5 8 6 6m-7 0 6-6 2-3M2 5h12M7 2h1m14 20-5-10-5 10m2-4h6"
                />
              </svg>
              {mode === "narrate" ? "Narration Language" : "Translation Route"}
            </span>
            <span className="section-hint">
              {mode === "narrate"
                ? "Direct speech synthesis without translation"
                : mode === "subtitle"
                  ? "Translate subtitles or text. No audio."
                  : "Auto-detect or lock source language"}
            </span>
          </div>

          <div className={mode === "narrate" ? "language-route-single" : "language-route-grid"}>
            <StudioSelect
              id="source-language"
              label="Source language"
              value={sourceLanguage}
              options={sourceOptions}
              disabled={disabled}
              onChange={setSourceLanguage}
              icon={
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                  <circle cx="12" cy="12" r="9" />
                  <path
                    strokeLinecap="round"
                    d="M3.6 9h16.8M3.6 15h16.8M12 3a14.5 14.5 0 0 0 0 18M12 3a14.5 14.5 0 0 1 0 18"
                  />
                </svg>
              }
            />

            {mode !== "narrate" && (
              <>
                <button
                  type="button"
                  className={`route-connector ${
                    sourceLanguage !== AUTO_SOURCE_LANGUAGE ? "route-connector-swappable" : ""
                  }`}
                  title={
                    sourceLanguage !== AUTO_SOURCE_LANGUAGE
                      ? "Click to swap source and target languages"
                      : "Translation direction"
                  }
                  aria-label="Swap source and target languages"
                  disabled={disabled || sourceLanguage === AUTO_SOURCE_LANGUAGE}
                  onClick={() => {
                    if (!disabled && sourceLanguage !== AUTO_SOURCE_LANGUAGE) {
                      const prevSource = sourceLanguage;
                      setSourceLanguage(targetLanguage);
                      setTargetLanguage(prevSource);
                    }
                  }}
                >
                  <span className="route-connector-circle">
                    <svg
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.9"
                      className="route-arrow-icon"
                    >
                      {sourceLanguage !== AUTO_SOURCE_LANGUAGE ? (
                        <path
                          strokeLinecap="round"
                          strokeLinejoin="round"
                          d="M7 16V4m0 0L3 8m4-4 4 4m6 0v12m0 0 4-4m-4 4-4-4"
                        />
                      ) : (
                        <path strokeLinecap="round" strokeLinejoin="round" d="M5 12h14m-6-6 6 6-6 6" />
                      )}
                    </svg>
                  </span>
                </button>

                <StudioSelect
                  id="target-language"
                  label="Target language"
                  value={targetLanguage}
                  options={targetOptions}
                  disabled={disabled}
                  onChange={setTargetLanguage}
                  icon={
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                      <path
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        d="m5 8 6 6m-7 0 6-6 2-3M2 5h12M7 2h1m14 20-5-10-5 10m2-4h6"
                      />
                    </svg>
                  }
                />
              </>
            )}
          </div>

          {mode === "narrate" ? (
            <div className="narrate-mode-note">
              {isSubtitleInput ? (
                <fieldset className="srt-timing-options" disabled={disabled}>
                  <legend className="muted text-sm">Subtitle timing</legend>
                  <label>
                    <input
                      type="radio"
                      name="srt-timing"
                      value="continuous"
                      checked={srtTiming === "continuous"}
                      onChange={() => setSrtTiming("continuous")}
                    />
                    Continuous narration
                  </label>
                  <label>
                    <input
                      type="radio"
                      name="srt-timing"
                      value="aligned"
                      checked={srtTiming === "aligned"}
                      onChange={() => setSrtTiming("aligned")}
                    />
                    Match subtitle timestamps
                  </label>
                </fieldset>
              ) : (
                <span className="muted italic text-sm">No translation needed</span>
              )}
            </div>
          ) : (
            profileOptions.length > 0 && (
              <div className="translation-profile-row">
                <StudioSelect
                  id="translation-profile"
                  label="Translation engine"
                  value={translationProfileId}
                  options={profileOptions}
                  disabled={disabled}
                  onChange={setTranslationProfileId}
                  icon={
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                      <path
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        d="M9.813 15.904 9 18.75l-.813-2.846a4.5 4.5 0 0 0-3.09-3.09L2.25 12l2.846-.813a4.5 4.5 0 0 0 3.09-3.09L9 5.25l.813 2.846a4.5 4.5 0 0 0 3.09 3.09L15.75 12l-2.846.813a4.5 4.5 0 0 0-3.09 3.09ZM18.259 8.715 18 9.75l-.259-1.035a3.375 3.375 0 0 0-2.455-2.456L14.25 6l1.036-.259a3.375 3.375 0 0 0 2.455-2.456L18 2.25l.259 1.035a3.375 3.375 0 0 0 2.456 2.456L21.75 6l-1.035.259a3.375 3.375 0 0 0-2.456 2.456ZM16.894 20.567 16.5 21.75l-.394-1.183a2.25 2.25 0 0 0-1.423-1.423L13.5 18.75l1.183-.394a2.25 2.25 0 0 0 1.423-1.423l.394-1.183.394 1.183a2.25 2.25 0 0 0 1.423 1.423l1.183.394-1.183.394a2.25 2.25 0 0 0-1.423 1.423Z"
                      />
                    </svg>
                  }
                />
              </div>
            )
          )}

          {mode === "narrate" && capabilities.text_normalization ? (
            <label className="normalize-text-option">
              <input
                type="checkbox"
                checked={normalizeText}
                disabled={disabled}
                onChange={(event) => setNormalizeText(event.target.checked)}
              />
              <span>
                Spell out numbers &amp; dates
                <span className="muted text-sm"> · uses an LLM, model cost applies</span>
              </span>
            </label>
          ) : null}

          {mode === "subtitle" ? (
            <div className="format-toggle" role="group" aria-label="Output format">
              {documentFormats.map((fmt) => {
                const locked = detectedDocumentFormat !== null;
                const pressed = (detectedDocumentFormat ?? outputDocumentFormat) === fmt;
                return (
                  <button
                    key={fmt}
                    type="button"
                    className={`mode-toggle-btn ${pressed ? "mode-toggle-btn-active" : ""}`}
                    aria-pressed={pressed}
                    disabled={disabled || (locked && !pressed)}
                    onClick={() => setOutputDocumentFormat(fmt)}
                  >
                    .{fmt}
                  </button>
                );
              })}
            </div>
          ) : null}
        </div>

        {/* Voice & Mastering */}
        {mode !== "subtitle" ? (
        <div className="form-section">
          <div className="section-label-row">
            <span className="section-title">
              <svg
                className="icon-inline"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                aria-hidden="true"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"
                />
                <path strokeLinecap="round" strokeLinejoin="round" d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v3" />
              </svg>
              Voice &amp; Audio Mastering
            </span>
            <span className="section-hint">
              {targetVoices.length} {targetVoices.length === 1 ? "voice" : "voices"} for{" "}
              {activeVoiceLanguage}
            </span>
          </div>

          {showEnginePicker ? (
            <div className="field-voice">
              <StudioSelect
                id="tts-engine"
                label="Voice engine"
                value={ttsEngine}
                options={engineOptions}
                disabled={disabled}
                onChange={handleEngineChange}
              />
              {selectedEngineFailed &&
              ttsEngine !== "edge" &&
              engines.some((e) => e.id === "edge" && e.available) ? (
                <button
                  type="button"
                  className="btn-ghost btn-xs"
                  onClick={() => handleEngineChange("edge")}
                >
                  Use Edge instead
                </button>
              ) : null}
            </div>
          ) : null}

          <div className="voice-mastering-grid">
            <div className="field-voice">
              <StudioSelect
                id="voice"
                label="Voice"
                value={voiceId}
                options={voiceOptions}
                disabled={disabled}
                onChange={setVoiceId}
                placeholder="No voice available"
                icon={
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"
                    />
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v3"
                    />
                  </svg>
                }
              />
            </div>

            <div className="field-row field-speed">
              <div className="label-with-value">
                <label htmlFor="speed">Speed</label>
                <span className="mono-badge">{Number.isFinite(speed) ? `${speed}x` : "—"}</span>
              </div>
              <div className="speed-control-card">
                <input
                  id="speed"
                  type="number"
                  min={SPEED_MIN}
                  max={SPEED_MAX}
                  step={0.1}
                  value={speed}
                  onChange={(event) => setSpeed(Number(event.target.value))}
                />
                <div className="speed-presets" role="group" aria-label="Narration speed presets">
                  {SPEED_PRESETS.map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      className={`chip-btn ${speed === preset ? "chip-btn-active" : ""}`}
                      onClick={() => setSpeed(preset)}
                    >
                      {preset}x
                    </button>
                  ))}
                </div>
              </div>
            </div>

            <div className="field-format">
              <StudioSelect
                id="output-format"
                label="Output format"
                value={outputFormat}
                options={formatOptions}
                disabled={disabled}
                onChange={(next) => setOutputFormat(next as OutputFormat)}
                icon={
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      d="M9 18V5l12-2v13M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0Zm12-2a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z"
                    />
                  </svg>
                }
              />
            </div>
          </div>
        </div>
        ) : null}

        {/* Story / SRT Input */}
        <div className="form-section">
          <div className="section-label-row">
            <span className="section-title">
              <svg
                className="icon-inline"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                aria-hidden="true"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"
                />
                <path strokeLinecap="round" strokeLinejoin="round" d="M14 2v6h6M16 13H8M16 17H8M10 9H8" />
              </svg>
              Source Script (Story Text or SRT Subtitles)
            </span>
            <div className="editor-metrics" aria-live="polite">
              {metrics.isSrt ? (
                <span className="srt-badge">
                  {mode !== "narrate"
                    ? "SRT Timecodes Detected"
                    : srtTiming === "aligned"
                      ? "SRT · Timed Narration"
                      : "SRT · Continuous Narration"}
                </span>
              ) : null}
              <span className="metric-item">{metrics.chars.toLocaleString()} chars</span>
              <span className="metric-sep">·</span>
              <span className="metric-item">{metrics.words.toLocaleString()} words</span>
              {metrics.estimatedChunks > 0 ? (
                <>
                  <span className="metric-sep">·</span>
                  <span className="metric-item">~{metrics.estimatedChunks} chunks</span>
                </>
              ) : null}
            </div>
          </div>

          <div className="field-row editor-wrapper">
            <div className="editor-toolbar">
              <label htmlFor="story-text">Paste story</label>
              <div className="editor-actions">
                {metrics.isSrt ? (
                  <button
                    type="button"
                    className="btn-ghost btn-xs"
                    onClick={handleCleanSrt}
                    title="Removes timing; output won't be synchronized"
                  >
                    Strip SRT timestamps
                  </button>
                ) : null}
                {text.length > 0 ? (
                  <button
                    type="button"
                    className="btn-ghost btn-xs"
                    onClick={() => handleTextChange("")}
                  >
                    Clear text
                  </button>
                ) : null}
              </div>
            </div>
            <textarea
              id="story-text"
              rows={8}
              placeholder="Paste your story chapter, article, or .srt subtitle content here..."
              value={text}
              onChange={(event) => handleTextChange(event.target.value)}
            />
            {pasteError ? (
              <div
                className="upload-error-msg"
                role="alert"
                style={{
                  color: "var(--destructive, #dc2626)",
                  fontSize: "0.85rem",
                  marginTop: "0.5rem",
                }}
              >
                {pasteError}
              </div>
            ) : null}
          </div>

          <div className="divider-or" aria-hidden="true">
            <span>OR IMPORT SCRIPT FILE</span>
          </div>

          <div
            className={`field-row upload-dropzone ${dragActive ? "upload-dropzone-active" : ""} ${
              file ? "upload-dropzone-has-file" : ""
            }`}
            onDragOver={handleDragOver}
            onDragLeave={handleDragLeave}
            onDrop={handleDrop}
          >
            <div className="upload-header">
              <div className="upload-title-group">
                <svg
                  className="upload-icon"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.75"
                  aria-hidden="true"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"
                  />
                </svg>
                <div>
                  <label htmlFor="story-file">Or upload a .txt, .srt, .vtt, or .ass file</label>
                  <p className="upload-subtext">
                    Drag &amp; drop or browse · Supports <code>.txt</code> and <code>.srt</code>{" "}
                    subtitle scripts (UTF-8)
                  </p>
                </div>
              </div>
              {file ? (
                <button
                  type="button"
                  className="btn-ghost btn-xs"
                  onClick={handleRemoveFile}
                >
                  Remove file
                </button>
              ) : null}
            </div>

            <input
              ref={fileInputRef}
              id="story-file"
              type="file"
              accept=".txt,.srt,.vtt,.ass,text/plain,text/vtt,text/x-ssa"
              onChange={(event) => handleFileChange(event.target.files?.[0] ?? null)}
            />

            {(fileError ?? assError) ? (
              <div
                className="upload-error-msg"
                role="alert"
                style={{
                  color: "var(--destructive, #dc2626)",
                  fontSize: "0.85rem",
                  marginTop: "0.5rem",
                }}
              >
                {fileError ?? assError}
              </div>
            ) : null}

            {file ? (
              <div className="selected-file-pill" aria-live="polite">
                <span className="file-pill-name">{uploadedDisplayName ?? file.name}</span>
                <span className="mono-badge">{formatFileSize(file.size)}</span>
              </div>
            ) : null}
          </div>

          {/* Analysis & Preview Panel */}
          {analysisError && !isAnalyzing ? (
            <p role="alert" className="alert-banner alert-error">
              Could not analyze the text: {analysisError}
            </p>
          ) : null}
          {(analysis || isAnalyzing) && (
            <div className="analysis-panel" aria-label="Text analysis summary">
              <div className="analysis-header">
                <span className="analysis-title">
                  <svg
                    className="icon-inline"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.75"
                    aria-hidden="true"
                  >
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      d="M9 12h6m-6 4h6m2 5H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5.5L19 7.5V19a2 2 0 0 1-2 2Z"
                    />
                  </svg>
                  Script Analysis
                </span>
                {isAnalyzing ? <span className="analysis-loading muted">Analyzing…</span> : null}
              </div>

              {analysis && (
                <>
                  <div className="analysis-metrics-grid">
                    <div className="analysis-metric">
                      <span className="metric-label">Detected language</span>
                      <span className="metric-value">
                        {languageLabel(analysis.language)} ({Math.round(analysis.confidence * 100)}%)
                      </span>
                    </div>
                    <div className="analysis-metric">
                      <span className="metric-label">Detected encoding</span>
                      <span className="metric-value">{analysis.encoding.toUpperCase()}</span>
                    </div>
                    <div className="analysis-metric">
                      <span className="metric-label">Chapters</span>
                      <span className="metric-value">
                        {analysis.chapters_count} {analysis.chapters_count === 1 ? "chapter" : "chapters"}
                      </span>
                    </div>
                    <div className="analysis-metric">
                      <span className="metric-label">Est. audio duration</span>
                      <span className="metric-value">{formatDuration(analysis.duration_estimate_seconds)}</span>
                    </div>
                    <div className="analysis-metric">
                      <span className="metric-label">Est. processing time</span>
                      <span className="metric-value">~{Math.round(analysis.process_time_estimate_seconds)}s</span>
                    </div>
                  </div>

                  {analysis.chapter_detection_uncertain ? (
                    <div role="alert" className="confidence-warning-banner">
                      Chapter detection is uncertain — please check the list before generating.
                    </div>
                  ) : null}

                  {analysis.chapters_preview.length > 0 ? (
                    <div className="chapter-preview">
                      <span className="metric-label">Detected structure</span>
                      <ol className="chapter-preview-list" aria-label="Detected chapters" tabIndex={0}>
                        {analysis.chapters_preview.slice(0, CHAPTER_PREVIEW_LIMIT).map((chapter) => (
                          <li key={`${chapter.ordinal ?? chapter.index}-${chapter.kind ?? "chapter"}`}>
                            <span className="chapter-kind">{chapterKindLabel(chapter.kind)}</span>
                            <span className="chapter-title">
                              {chapterTitle(chapter.title, chapter.kind)}
                            </span>
                          </li>
                        ))}
                      </ol>
                      {analysis.chapters_preview.length > CHAPTER_PREVIEW_LIMIT ||
                      analysis.chapters_preview_truncated ? (
                        <p className="chapter-preview-more">
                          Showing the first {Math.min(CHAPTER_PREVIEW_LIMIT, analysis.chapters_preview.length)} of{" "}
                          {analysis.chapters_span_count ?? analysis.chapters_preview.length} detected sections.
                        </p>
                      ) : null}
                    </div>
                  ) : null}

                  {(analysis.needs_confirmation || analysis.confidence < 0.7) && confirmedCandidate !== sourceLanguage && (
                    <div role="alert" className="confidence-warning-banner">
                      <div className="warning-text">
                        {analysis.confidence < 0.7
                          ? `Low language detection confidence (${Math.round(analysis.confidence * 100)}%).`
                          : "The text is too short to be sure of its language."}{" "}
                        Please confirm the language:
                      </div>
                      {analysis.candidates && analysis.candidates.length > 0 && (
                        <div className="candidate-language-chips">
                          {analysis.candidates.map((cand) => (
                            <button
                              key={cand.language}
                              type="button"
                              className="chip-btn candidate-chip"
                              onClick={() => {
                                setSourceLanguage(cand.language);
                                setConfirmedCandidate(cand.language);
                              }}
                            >
                              {languageDisplayName(cand.language)} ({Math.round(cand.confidence * 100)}%)
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  <div className="preview-listen-row">
                    <button
                      type="button"
                      className="btn-ghost btn-xs listen-preview-btn"
                      disabled={disabled || previewLoading || previewPlaying || !voiceId}
                      onClick={handleListenPreview}
                    >
                      <svg
                        className="btn-icon"
                        viewBox="0 0 24 24"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="2"
                        aria-hidden="true"
                      >
                        <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
                        <path d="M19.07 4.93a10 10 0 0 1 0 14.14M15.54 8.46a5 5 0 0 1 0 7.07" />
                      </svg>
                      {previewLoading ? "Loading preview..." : previewPlaying ? "Playing..." : "Listen"}
                    </button>
                    {previewError && (
                      <span className="preview-error-text text-xs text-rose-500" role="alert">
                        {previewError}
                      </span>
                    )}
                    <audio
                      ref={previewAudioRef}
                      onEnded={() => setPreviewPlaying(false)}
                      onError={() => setPreviewPlaying(false)}
                      style={{ display: "none" }}
                      aria-hidden="true"
                    />
                  </div>
                </>
              )}
            </div>
          )}
        </div>

        <button type="submit" className="btn-generate" disabled={!ready || pasteError !== null || assError !== null}>
          <svg
            className="btn-icon"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            aria-hidden="true"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              d="M2 10v3m4-7v11m4-14v18m4-13v7m4-10v13m4-8v3"
            />
          </svg>
          Generate
        </button>
      </fieldset>
    </form>
  );
}
