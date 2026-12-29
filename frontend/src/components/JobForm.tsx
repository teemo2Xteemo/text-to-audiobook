import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";

import type {
  Capabilities,
  CreateJobInput,
  DocumentFormat,
  JobMode,
  OutputFormat,
  SrtTiming,
} from "../api/types";
import { useStoryAnalysis, useSubtitleFormat } from "../hooks/useStoryAnalysis";
import { utf8ByteLength } from "../lib/bytes";
import {
  ALLOWED_FILE_EXTENSIONS,
  AUTO_SOURCE_LANGUAGE,
  MAX_FILE_SIZE_BYTES,
  SPEED_DEFAULT,
  SPEED_MAX,
  SPEED_MIN,
  TTS_ENGINE_STORAGE_KEY,
  UNKNOWN_LANGUAGE,
} from "../lib/constants";
import { envDefaultSourceLanguage, envDefaultTargetLanguage } from "../lib/env";
import {
  canGenerate,
  countLabel,
  formatDuration,
  friendlyError,
  languageDisplayName,
  languageLabel,
  resolveSourceDefault,
  resolveTargetDefault,
  stripSrtToText,
  voicesForTarget,
} from "../lib/jobUi";
import { RadioCard, SelectField } from "./Fields";
import { Icon } from "./Icon";
import { Note, TechnicalDetails } from "./Note";
import { StoryCheck } from "./StoryCheck";
import { VoicePicker } from "./VoicePicker";

type JobFormProps = {
  capabilities: Capabilities;
  disabled: boolean;
  /** Off screen while a job is open. What the user entered stays. */
  hidden?: boolean;
  /** Goes up when the story in the form is done with. */
  storyRevision?: number;
  onSubmit: (input: CreateJobInput) => void;
  /** error_type of the last failed create request, if any. */
  createErrorType?: string | null;
  createErrorMessage?: string | null;
  /** HTTP status of that request. 0 when the server did not answer. */
  createStatus?: number | null;
  /** Shown under the story. */
  children?: ReactNode;
};

function readStoredEngine(): string {
  try {
    return localStorage.getItem(TTS_ENGINE_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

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

function formatLimit(bytes: number): string {
  const mb = bytes / (1024 * 1024);
  return mb >= 1 ? `${Math.floor(mb)} MB` : formatFileSize(bytes);
}

/** Seconds mean nothing in an estimate of minutes. */
function roundEstimate(seconds: number): number {
  return seconds < 60 ? Math.max(1, seconds) : Math.round(seconds / 60) * 60;
}

const MODES: { value: JobMode; label: string; detail: string }[] = [
  {
    value: "translate",
    label: "Translate and narrate",
    detail: "An audiobook in another language",
  },
  { value: "narrate", label: "Narrate as written", detail: "Same language, no translation cost" },
  { value: "subtitle", label: "Translate text only", detail: "A TXT or subtitle file, no audio" },
];

const DOCUMENT_FORMATS: readonly DocumentFormat[] = ["txt", "srt", "vtt", "ass"];

export function JobForm({
  capabilities,
  disabled: busy,
  hidden = false,
  storyRevision = 0,
  onSubmit,
  createErrorType,
  createErrorMessage,
  createStatus,
  children,
}: JobFormProps) {
  const disabled = busy || hidden;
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
  const [profileChoice, setProfileChoice] = useState(defaultProfileId);
  // The list can change after a reload of the capabilities.
  const profiles = capabilities.translation_profiles ?? [];
  const translationProfileId = profiles.some((p) => p.id === profileChoice)
    ? profileChoice
    : defaultProfileId;
  const [voiceChoice, setVoiceChoice] = useState("");
  const [speed, setSpeed] = useState(SPEED_DEFAULT);
  const [outputFormat, setOutputFormat] = useState<OutputFormat>("mp3");
  const [documentFormat, setDocumentFormat] = useState<DocumentFormat>("txt");
  const [srtTiming, setSrtTiming] = useState<SrtTiming>("continuous");
  const [normalizeText, setNormalizeText] = useState(false);
  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [confirmedLanguage, setConfirmedLanguage] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (storyRevision > 0) {
      setText("");
      setFile(null);
      setFileError(null);
      setConfirmedLanguage(null);
    }
  }, [storyRevision]);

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

  const subtitleFormat = useSubtitleFormat(text, file);
  const { analysis, analyzing, error: analysisError } = useStoryAnalysis(
    text,
    file,
    pasteError !== null,
  );

  const isSubtitleInput =
    /\.(srt|vtt)$/i.test(file?.name ?? "") || subtitleFormat === "srt" || subtitleFormat === "vtt";
  const assError =
    mode !== "subtitle" && (/\.ass$/i.test(file?.name ?? "") || subtitleFormat === "ass")
      ? "ASS subtitles can only be used with “Translate text only”. Choose that, or use an SRT or VTT file."
      : null;
  const storyError = fileError ?? assError ?? pasteError;

  const detected = analysis && analysis.language !== UNKNOWN_LANGUAGE ? analysis.language : "";
  /** The language of the story as far as it is known. Empty until Auto is resolved. */
  const storyLanguage =
    sourceLanguage === AUTO_SOURCE_LANGUAGE ? detected : sourceLanguage;
  const voiceLanguage = mode === "narrate" ? storyLanguage : targetLanguage;
  const voices = useMemo(
    () => voicesForTarget(capabilities.voices, voiceLanguage, ttsEngine || undefined),
    [capabilities.voices, voiceLanguage, ttsEngine],
  );
  const voiceId = voices.find((voice) => voice.id === voiceChoice)?.id ?? voices[0]?.id ?? "";

  const hasStory = file !== null || text.trim().length > 0;
  const ready =
    canGenerate({
      capabilitiesLoaded: true,
      targetLanguage: mode === "narrate" ? sourceLanguage : targetLanguage,
      hasVoice: Boolean(voiceId),
      text,
      file,
      speed,
      requiresVoice: mode !== "subtitle",
    }) && storyError === null;

  const askLanguage =
    analysis !== null &&
    (analysis.needs_confirmation || analysis.confidence < 0.7) &&
    (confirmedLanguage === null || confirmedLanguage !== sourceLanguage);
  const sameLanguage =
    mode === "translate" && storyLanguage !== "" && storyLanguage === targetLanguage;

  const noVoiceText =
    voiceLanguage === ""
      ? "The voices appear when the language of your story is known."
      : `There is no voice for ${languageDisplayName(voiceLanguage)} here. Choose another language or voice engine.`;

  /** Why the button is off, or what will come out of it. */
  function outcome(): string {
    if (storyError) {
      return "Fix the story first.";
    }
    if (!hasStory) {
      return "Add a story to start.";
    }
    if (mode !== "subtitle" && !voiceId) {
      return analyzing && voiceLanguage === "" ? "Checking the language…" : noVoiceText;
    }
    if (!ready) {
      return "Choose the languages first.";
    }
    if (!analysis) {
      return analyzing ? "Checking your story…" : "";
    }
    if (mode === "subtitle") {
      return `${countLabel(analysis.chapters_count, "chapter")} to translate.`;
    }
    const audio = formatDuration(roundEstimate(analysis.duration_estimate_seconds / speed));
    const work = formatDuration(roundEstimate(analysis.process_time_estimate_seconds));
    return `About ${audio} of audio, ready in roughly ${work}.`;
  }

  function changeText(value: string) {
    setText(value);
    if (value.trim()) {
      setFile(null);
      setFileError(null);
    }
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

  function chooseFile(next: File | null) {
    if (fileInputRef.current) {
      // Choosing the same file again must count as a change.
      fileInputRef.current.value = "";
    }
    if (!next) {
      return;
    }
    const problem = validateFile(next);
    setFileError(problem);
    setFile(problem ? null : next);
    if (!problem) {
      setText("");
    }
  }

  const chooseFileRef = useRef(chooseFile);
  chooseFileRef.current = chooseFile;

  // A file can be dropped anywhere on the page.
  useEffect(() => {
    if (disabled) {
      return;
    }
    const hasFiles = (event: DragEvent) =>
      Array.from(event.dataTransfer?.types ?? []).includes("Files");
    function over(event: DragEvent) {
      if (hasFiles(event)) {
        event.preventDefault();
        setDragging(true);
      }
    }
    function leave(event: DragEvent) {
      if (event.relatedTarget === null) {
        setDragging(false);
      }
    }
    function drop(event: DragEvent) {
      const dropped = event.dataTransfer?.files?.[0];
      setDragging(false);
      if (dropped) {
        event.preventDefault();
        chooseFileRef.current(dropped);
      }
    }
    window.addEventListener("dragover", over);
    window.addEventListener("dragleave", leave);
    window.addEventListener("drop", drop);
    return () => {
      window.removeEventListener("dragover", over);
      window.removeEventListener("dragleave", leave);
      window.removeEventListener("drop", drop);
    };
  }, [disabled]);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!ready || disabled) {
      return;
    }
    const narrated = mode !== "subtitle";
    onSubmit({
      source_language: sourceLanguage,
      target_language: mode === "narrate" ? sourceLanguage : targetLanguage,
      voice: narrated ? voiceId || undefined : undefined,
      speed,
      output_format: outputFormat,
      translation_profile_id: mode === "narrate" ? undefined : translationProfileId || undefined,
      mode,
      ttsEngine: narrated && ttsEngine && ttsEngine !== defaultEngineId ? ttsEngine : undefined,
      srt_timing: mode === "narrate" && isSubtitleInput ? srtTiming : undefined,
      normalize_text:
        mode === "narrate" && capabilities.text_normalization && normalizeText ? true : undefined,
      document_format: narrated ? undefined : (subtitleFormat ?? documentFormat),
      ...(file ? { file } : { text }),
    });
  }

  const sourceOptions = [
    {
      value: AUTO_SOURCE_LANGUAGE,
      label:
        sourceLanguage === AUTO_SOURCE_LANGUAGE && detected
          ? `Auto (${languageDisplayName(detected)})`
          : "Auto-detect",
    },
    ...(mode === "narrate" ? narrateLanguages : translateLanguages).map((code) => ({
      value: code,
      label: languageLabel(code),
    })),
  ];
  const choosable = mode === "narrate" ? narrateLanguages : translateLanguages;
  const canSwap =
    sourceLanguage !== AUTO_SOURCE_LANGUAGE && translateLanguages.includes(sourceLanguage);
  const edgeAvailable =
    ttsEngine !== "edge" && engines.some((engine) => engine.id === "edge" && engine.available);
  const profile = profiles.find((item) => item.id === translationProfileId);
  const moreSummary = [
    mode === "narrate" ? null : profile?.label,
    mode === "subtitle" ? null : engineLabel,
    mode === "subtitle" ? null : outputFormat.toUpperCase(),
  ]
    .filter(Boolean)
    .join(", ");
  const sample = (
    (mode === "narrate" ? text.trim() || analysis?.preview_lines.join(" ") : "") ||
    getVoicePreviewSample(voiceLanguage, "Audio preview")
  ).slice(0, 200);
  const characters = file
    ? analysis && !analysis.chapters_preview_truncated && analysis.chapters_preview.length > 0
      ? analysis.chapters_preview.reduce((sum, chapter) => sum + chapter.char_count, 0)
      : null
    : text.trim().length;
  const createError = createErrorType
    ? friendlyError(createErrorType, createErrorMessage)
    : null;

  return (
    <form
      className="start"
      onSubmit={handleSubmit}
      onKeyDown={(event) => {
        // Enter on an option must not start a job.
        if (
          event.key === "Enter" &&
          event.target instanceof HTMLInputElement &&
          ["radio", "checkbox", "range"].includes(event.target.type)
        ) {
          event.preventDefault();
        }
      }}
      aria-label="New audiobook"
    >
      <fieldset className="start-fields" disabled={disabled}>
        <section className="story" aria-label="Story">
          <div className="story-file">
            <h1 tabIndex={-1}>{file ? file.name : "Start with a story"}</h1>
            {file ? (
              <div className="story-actions">
                <button
                  type="button"
                  className="button"
                  onClick={() => fileInputRef.current?.click()}
                >
                  <Icon name="up" size={18} />
                  Replace
                </button>
                <button type="button" className="button" onClick={() => setFile(null)}>
                  <Icon name="x" size={18} />
                  Remove
                </button>
              </div>
            ) : null}
          </div>
          {file ? null : (
            <div className="sheet paste">
              <label htmlFor="story-text">Paste your text</label>
              <textarea
                id="story-text"
                placeholder="Paste a chapter, a whole book, or subtitles"
                value={text}
                onChange={(event) => changeText(event.target.value)}
              />
              <div className="paste-foot">
                {text ? (
                  <>
                    {subtitleFormat === "srt" || subtitleFormat === "vtt" ? (
                      <button
                        type="button"
                        className="button"
                        title="The audio will not follow the subtitle times"
                        onClick={() => setText(stripSrtToText(text))}
                      >
                        Remove subtitle times
                      </button>
                    ) : null}
                    <button type="button" className="button" onClick={() => changeText("")}>
                      Clear text
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      type="button"
                      className="button"
                      onClick={() => fileInputRef.current?.click()}
                    >
                      <Icon name="up" size={18} />
                      Choose a file
                    </button>
                    <span className="hint">
                      <span className="desktop-only">or drop it anywhere on this page. </span>
                      TXT, SRT, VTT or ASS, up to {formatLimit(maxUploadBytes)}.
                    </span>
                  </>
                )}
              </div>
            </div>
          )}
          <input
            ref={fileInputRef}
            type="file"
            className="sr-only"
            tabIndex={-1}
            aria-label="Story file"
            accept=".txt,.srt,.vtt,.ass,text/plain,text/vtt,text/x-ssa"
            onChange={(event) => chooseFile(event.target.files?.[0] ?? null)}
          />
          {storyError ? (
            <p role="alert" className="error-text">
              {storyError}
            </p>
          ) : null}
          {hasStory ? (
            <StoryCheck
              analysis={analysis}
              analyzing={analyzing}
              error={analysisError}
              characters={characters}
              fileSize={file ? formatFileSize(file.size) : null}
              languages={choosable}
              askLanguage={askLanguage}
              onConfirmLanguage={(language) => {
                setSourceLanguage(language);
                setConfirmedLanguage(language);
              }}
            />
          ) : null}
        </section>

        <aside className="options" aria-label="Audiobook settings">
          <fieldset className="group">
            <legend>What to make</legend>
            <div className="picks">
              {MODES.map(({ value, label, detail }) => (
                <RadioCard
                  key={value}
                  name="mode"
                  label={label}
                  detail={detail}
                  checked={mode === value}
                  onChange={() => handleModeChange(value)}
                />
              ))}
            </div>
          </fieldset>

          <div className="languages">
            <SelectField
              id="source-language"
              label="Story is in"
              value={sourceLanguage}
              options={sourceOptions}
              onChange={setSourceLanguage}
            />
            {mode === "narrate" ? null : (
              <>
                <button
                  type="button"
                  className="icon-button"
                  aria-label="Swap languages"
                  title={canSwap ? "Swap languages" : "Choose the story language first"}
                  disabled={!canSwap}
                  onClick={() => {
                    setSourceLanguage(targetLanguage);
                    setTargetLanguage(sourceLanguage);
                  }}
                >
                  <Icon name="swap" />
                </button>
                <SelectField
                  id="target-language"
                  label="Translate to"
                  value={targetLanguage}
                  options={translateLanguages.map((code) => ({
                    value: code,
                    label: languageLabel(code),
                  }))}
                  onChange={setTargetLanguage}
                />
              </>
            )}
          </div>

          {sameLanguage ? (
            <Note
              title={`This story is already in ${languageDisplayName(targetLanguage)}`}
              actions={
                <button
                  type="button"
                  className="button"
                  onClick={() => handleModeChange("narrate")}
                >
                  Narrate as written
                </button>
              }
            >
              <span>Narrate it as written and skip the translation cost.</span>
            </Note>
          ) : null}

          {mode === "narrate" && isSubtitleInput ? (
            <fieldset className="group">
              <legend>Timing</legend>
              <div className="picks">
                <RadioCard
                  name="srt-timing"
                  label="Read straight through"
                  detail="Ignores the subtitle times"
                  checked={srtTiming === "continuous"}
                  onChange={() => setSrtTiming("continuous")}
                />
                <RadioCard
                  name="srt-timing"
                  label="Match the subtitle times"
                  detail="Each line starts when its subtitle does"
                  checked={srtTiming === "aligned"}
                  onChange={() => setSrtTiming("aligned")}
                />
              </div>
            </fieldset>
          ) : null}

          {mode === "subtitle" ? (
            <div>
              <SelectField
                id="document-format"
                label="Save as"
                value={subtitleFormat ?? documentFormat}
                options={DOCUMENT_FORMATS.map((format) => ({
                  value: format,
                  label: format.toUpperCase(),
                  disabled: subtitleFormat !== null && subtitleFormat !== format,
                }))}
                onChange={(next) => setDocumentFormat(next as DocumentFormat)}
              />
              {subtitleFormat ? <p className="hint">Subtitles keep the format of your file.</p> : null}
            </div>
          ) : (
            <>
              <VoicePicker
                silent={hidden}
                key={ttsEngine}
                voices={voices}
                value={voiceId}
                onChange={setVoiceChoice}
                sample={sample}
                speed={speed}
                engine={ttsEngine}
                emptyText={noVoiceText}
                onUseEdge={edgeAvailable ? () => handleEngineChange("edge") : undefined}
              />
              <div className="speed">
                <label htmlFor="speed">Reading speed</label>
                <output htmlFor="speed">{speed.toFixed(2)}×</output>
                <input
                  id="speed"
                  type="range"
                  min={SPEED_MIN}
                  max={SPEED_MAX}
                  step={0.05}
                  value={speed}
                  aria-valuetext={`${speed.toFixed(2)} times`}
                  onChange={(event) => setSpeed(Number(event.target.value))}
                />
              </div>
            </>
          )}

          {mode === "narrate" && capabilities.text_normalization ? (
            <label className="check">
              <input
                type="checkbox"
                checked={normalizeText}
                onChange={(event) => setNormalizeText(event.target.checked)}
              />
              <span>
                <strong>Spell out numbers and dates</strong>
                <small>Uses an AI model, which may cost money</small>
              </span>
            </label>
          ) : null}

          {mode === "subtitle" && profiles.length === 0 ? null : (
            <details className="more">
              <summary>
                {mode === "translate"
                  ? "Engines and file format"
                  : mode === "narrate"
                    ? "Voice engine and file format"
                    : "Translation engine"}
                <span>{moreSummary}</span>
              </summary>
              <div>
                {mode !== "narrate" && profiles.length > 0 ? (
                  <>
                    <SelectField
                      id="translation-profile"
                      label="Translation engine"
                      value={translationProfileId}
                      options={profiles.map((item) => ({ value: item.id, label: item.label }))}
                      onChange={setProfileChoice}
                    />
                    {profile?.description ? <p className="hint">{profile.description}</p> : null}
                  </>
                ) : null}
                {mode !== "subtitle" && showEnginePicker ? (
                  <SelectField
                    id="tts-engine"
                    label="Voice engine"
                    value={ttsEngine}
                    options={engines.map((engine) => ({
                      value: engine.id,
                      label: `${engine.label}, ${engine.cost_label}${engine.available ? "" : ", not configured"}`,
                      disabled: !engine.available,
                    }))}
                    onChange={handleEngineChange}
                  />
                ) : null}
                {mode !== "subtitle" ? (
                  <SelectField
                    id="output-format"
                    label="Audio file"
                    value={outputFormat}
                    options={[
                      { value: "mp3", label: "MP3, smaller file" },
                      { value: "wav", label: "WAV, lossless" },
                    ]}
                    onChange={(next) => setOutputFormat(next as OutputFormat)}
                  />
                ) : null}
              </div>
            </details>
          )}

          <div className="create">
            {createError ? (
              <Note
                tone="error"
                title={createStatus === 0 ? "Cannot reach the server" : createError.summary}
                actions={
                  selectedEngineFailed && edgeAvailable ? (
                    <button
                      type="button"
                      className="button"
                      onClick={() => handleEngineChange("edge")}
                    >
                      Use Edge instead
                    </button>
                  ) : null
                }
              >
                <span>
                  {createStatus === 0
                    ? "Your story is still here. Check that the app is running, then try again."
                    : createErrorMessage}
                </span>
                <TechnicalDetails type={createErrorType} message={createErrorMessage} />
              </Note>
            ) : null}
            <button type="submit" className="button button-main button-create" disabled={!ready}>
              {busy ? "Creating…" : mode === "subtitle" ? "Translate text" : "Create audiobook"}
            </button>
            <p aria-live="polite" className="hint">
              {outcome()}
            </p>
          </div>
        </aside>
        {children}
      </fieldset>
      {dragging ? (
        <div className="drop-cover" aria-hidden="true">
          Drop your story here
        </div>
      ) : null}
    </form>
  );
}
