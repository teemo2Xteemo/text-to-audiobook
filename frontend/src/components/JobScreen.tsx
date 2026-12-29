import { useEffect, useRef, useState } from "react";

import type { ApiError, Capabilities, JobStatusResponse } from "../api/types";
import { useChapters } from "../hooks/useChapters";
import { usePlayer } from "../hooks/usePlayer";
import { apiBaseUrl } from "../lib/env";
import {
  countLabel,
  formatDuration,
  friendlyError,
  isTerminalStatus,
  languageDisplayName,
  pipelineStepsForMode,
  playerSrc,
  progressCopy,
  progressDetail,
  stepVisualState,
  voiceDisplayParts,
} from "../lib/jobUi";
import { ChapterList } from "./ChapterList";
import { Icon } from "./Icon";
import { M4bExport } from "./M4bExport";
import { Note, TechnicalDetails } from "./Note";
import { Player } from "./Player";
import { ProgressStrip } from "./ProgressStrip";
import { SaveLink, SaveRow } from "./SaveRow";

type JobScreenProps = {
  job: JobStatusResponse;
  name: string;
  capabilities: Capabilities | null;
  reconnecting: boolean;
  continuing: boolean;
  continueError: string | null;
  /** Why the status of a running job cannot be read any more. */
  pollError: ApiError | null;
  onReopen: () => void;
  onContinueWithEdge: () => void;
  onRefresh: () => void;
};

export function JobScreen({
  job,
  name,
  capabilities,
  reconnecting,
  continuing,
  continueError,
  pollError,
  onReopen,
  onContinueWithEdge,
  onRefresh,
}: JobScreenProps) {
  const heading = useRef<HTMLHeadingElement | null>(null);
  // A chapter made again replaces the joined audio behind the same address.
  const [audioRevision, setAudioRevision] = useState(0);
  const chapters = useChapters(job, () => {
    setAudioRevision((current) => current + 1);
    onRefresh();
  });
  const player = usePlayer(job.job_id, chapters.total);
  const { total, ready, regenerating } = chapters;
  const hasChapters = total > 1;
  const running = !isTerminalStatus(job.status);
  const missing = total - ready;

  useEffect(() => heading.current?.focus(), []);

  const versioned = (url: string) => (audioRevision ? `${url}?v=${audioRevision}` : url);
  const audioUrl = job.audio_url ? versioned(job.audio_url) : null;
  const format = job.output_format.toUpperCase();
  const steps = pipelineStepsForMode(job.mode);
  const step = steps.find((item) => stepVisualState(job, item) === "active");
  const duration =
    chapters.overview.length === total
      ? chapters.overview.reduce((sum, item) => sum + (item.duration_ms ?? 0), 0) / 1000
      : 0;

  function readyLine(): string {
    if (job.mode === "subtitle") {
      return `Your translation is ready: ${countLabel(job.line_total ?? 0, "line")}.`;
    }
    const facts = [
      hasChapters ? countLabel(total, "chapter") : "",
      duration > 0 ? formatDuration(duration) : "",
    ].filter(Boolean);
    return facts.length > 0
      ? `Your audiobook is ready: ${facts.join(", ")}.`
      : "Your audiobook is ready.";
  }

  function failure() {
    if (regenerating > 0) {
      return (
        <Note title={`Making ${countLabel(regenerating, "chapter")} again`}>
          <span>You can keep listening to the ones that are ready.</span>
        </Note>
      );
    }
    const { summary } = friendlyError(job.error_type, job.message);
    const failedStep = steps.find((item) => stepVisualState(job, item) === "error");
    const partial = hasChapters && ready > 0 && missing > 0;
    return (
      <Note
        tone="error"
        title={
          partial
            ? `${countLabel(missing, "chapter")} could not be finished`
            : `${job.mode === "subtitle" ? "The translation" : "The audiobook"} could not be finished`
        }
        actions={
          <>
            {job.continue_with_edge ? (
              <button
                type="button"
                className="button button-main"
                disabled={continuing}
                onClick={onContinueWithEdge}
              >
                Finish with Edge
              </button>
            ) : null}
            <button
              type="button"
              className={job.continue_with_edge ? "button" : "button button-main"}
              onClick={() => void chapters.retryUnfinished()}
            >
              <Icon name="redo" size={18} />
              {partial ? `Retry ${countLabel(missing, "chapter")}` : "Try again"}
            </button>
          </>
        }
      >
        {partial ? (
          <span>
            {ready === 1 ? "The other one is" : `The other ${ready} are`} ready. Retrying only makes
            the missing ones.
          </span>
        ) : null}
        <span>
          {failedStep ? `Stopped at “${failedStep.label}”. ` : ""}
          {summary}
        </span>
        {job.continue_with_edge && job.tts_mix_warning ? <span>{job.tts_mix_warning}</span> : null}
        <TechnicalDetails type={job.error_type} message={job.message} />
      </Note>
    );
  }

  const [saveOpen, setSaveOpen] = useState(false);

  const wholePlaying = player.playing && player.track?.ordinal === null;

  function playWhole(url: string) {
    const src = playerSrc(apiBaseUrl(), url);
    if (wholePlaying || player.track?.src === src) {
      player.toggle();
    } else {
      player.start({ src, title: name, ordinal: null });
    }
  }

  function files() {
    if (job.mode === "subtitle") {
      return job.document_url ? (
        <SaveRow
          title={`${countLabel(job.line_total ?? 0, "line")} translated`}
          detail={`${(job.document_format ?? "txt").toUpperCase()} file`}
        >
          <SaveLink href={job.document_url} label="Save translation" main />
        </SaveRow>
      ) : null;
    }
    return (
      <>
        {hasChapters && !running && missing === 0 ? (
          <M4bExport jobId={job.job_id} revision={chapters.revision} />
        ) : null}
        {audioUrl ? (
          <SaveRow title={hasChapters ? "One long track" : "Audiobook"} detail={format}>
            <div className="save-row-actions">
              {hasChapters ? (
                <button
                  type="button"
                  className="icon-button"
                  aria-label={wholePlaying ? "Pause the long track" : "Play the long track"}
                  onClick={() => playWhole(audioUrl)}
                >
                  <Icon name={wholePlaying ? "pause" : "play"} />
                </button>
              ) : null}
              <SaveLink href={audioUrl} label={`Save ${format}`} main={!hasChapters} />
            </div>
          </SaveRow>
        ) : null}
        {hasChapters && job.zip_url && ready > 0 ? (
          <SaveRow
            title={missing > 0 ? countLabel(ready, "ready chapter") : `${total} separate chapters`}
            detail={`ZIP, one ${format} each`}
          >
            <SaveLink
              href={job.zip_url}
              label={missing > 0 ? "Save ready chapters as ZIP" : "Save chapters as ZIP"}
            />
          </SaveRow>
        ) : null}
        {job.subtitles_url ? (
          <SaveRow title="Subtitles" detail="SRT, timed to the audio">
            <SaveLink href={job.subtitles_url} label="Save subtitles" />
          </SaveRow>
        ) : null}
      </>
    );
  }

  const canSave = Boolean(audioUrl || job.document_url || (hasChapters && ready > 0));
  const voice = capabilities?.voices.find((item) => item.id === job.voice);
  const engine = capabilities?.tts_engines?.find((item) => item.id === job.tts_engine);
  const profile = capabilities?.translation_profiles?.find(
    (item) => item.provider === job.translation_provider && item.model === job.translation_model,
  );
  const settings: [string, string | null | undefined][] = [
    [
      job.mode === "narrate" ? "Language" : "Languages",
      job.mode === "narrate"
        ? languageDisplayName(job.source_language)
        : `${languageDisplayName(job.source_language)} to ${languageDisplayName(job.target_language)}`,
    ],
    ["Translation", profile?.label ?? job.translation_model],
    ...(job.mode === "subtitle"
      ? []
      : ([
          ["Voice", voice ? voiceDisplayParts(voice).title : job.voice],
          ["Reading speed", `${job.speed}×`],
          ["Voice engine", engine?.label ?? job.tts_engine],
          ["Audio file", format],
        ] as [string, string | null | undefined][])),
  ];

  return (
    <>
      <main className={`job job-${job.status}`}>
        <section className="job-head" aria-label="Progress">
          <h1 ref={heading} tabIndex={-1}>
            {name}
          </h1>
          <p className="sr-only" role="status">
            {running ? step?.label : job.status === "completed" ? "Ready" : ""}
          </p>

          {reconnecting ? (
            <Note title="Reconnecting…" tone="error">
              <span>The server is not answering. Your audiobook keeps its progress.</span>
            </Note>
          ) : null}

          {pollError ? (
            <Note
              tone="error"
              title={
                pollError.status === 404
                  ? "This audiobook is no longer on the server"
                  : friendlyError(pollError.error_type, pollError.message).summary
              }
              actions={
                pollError.status === 404 ? null : (
                  <button type="button" className="button" onClick={onReopen}>
                    Try again
                  </button>
                )
              }
            >
              <span>
                {pollError.status === 404
                  ? "Start a new one to make it again."
                  : "What you see below may be out of date."}
              </span>
              <TechnicalDetails type={pollError.error_type} message={pollError.message} />
            </Note>
          ) : null}

          {running && pollError?.status !== 404 ? (
            <>
              <div className="headline">
                <strong>{progressCopy(job)}</strong>
                <span>{progressDetail(job)}</span>
              </div>
              <ProgressStrip job={job} chapters={chapters.overview} />
              <ol className="steps" aria-label="Steps">
                {steps.map((item) => {
                  const state = stepVisualState(job, item);
                  return (
                    <li
                      key={item.label}
                      className={`step-${state}`}
                      aria-current={state === "active" ? "step" : undefined}
                    >
                      {state === "done" ? <Icon name="check" size={16} /> : null}
                      {item.label}
                    </li>
                  );
                })}
              </ol>
            </>
          ) : null}

          {job.status === "completed" ? <p className="ready-line">{readyLine()}</p> : null}
          {job.status === "failed" ? failure() : null}
          {job.status === "failed" && hasChapters ? (
            <ProgressStrip job={job} chapters={chapters.overview} />
          ) : null}
          {job.tts_mix_warning && !(job.status === "failed" && job.continue_with_edge) ? (
            <p className="hint" role="status">
              {job.tts_mix_warning}
            </p>
          ) : null}
          {continueError ? (
            <p role="alert" className="error-text">
              {continueError}
            </p>
          ) : null}
          {!hasChapters && chapters.retryError ? (
            <p role="alert" className="error-text">
              {chapters.retryError}
            </p>
          ) : null}
          {audioUrl && !hasChapters ? (
            <button
              type="button"
              className="button button-main button-start"
              onClick={() => playWhole(audioUrl)}
            >
              <Icon name={wholePlaying ? "pause" : "play"} />
              {wholePlaying ? "Pause" : "Play audiobook"}
            </button>
          ) : null}
        </section>

        <aside className="job-side" aria-label="Files and settings">
          {running && hasChapters ? (
            <section className="listen">
              <h2>Listen while you wait</h2>
              <p>
                Play or save any finished chapter now. If you start another audiobook, this one keeps
                going and stays on the start page.
              </p>
            </section>
          ) : null}
          {canSave ? (
            <section className="save">
              <h2 className={running ? undefined : "desktop-only"}>
                {running || missing > 0 ? "Save what is ready" : "Save your files"}
              </h2>
              {running ? null : (
                <button
                  type="button"
                  className="button button-main phone-only save-toggle"
                  aria-expanded={saveOpen}
                  onClick={() => setSaveOpen((open) => !open)}
                >
                  <Icon name="down" size={18} />
                  {missing > 0 ? "Save what is ready" : "Save your files"}
                </button>
              )}
              <div className={running || saveOpen ? "save-list" : "save-list save-list-closed"}>
                {files()}
              </div>
            </section>
          ) : null}
          <section className="settings-used">
            <h2>Settings used</h2>
            <dl>
              {settings.map(([term, value]) =>
                value ? (
                  <div key={term}>
                    <dt>{term}</dt>
                    <dd>{value}</dd>
                  </div>
                ) : null,
              )}
            </dl>
          </section>
        </aside>

        {hasChapters ? (
          <ChapterList job={job} chapters={chapters} player={player} />
        ) : null}
      </main>
      <Player player={player} bookName={name} />
    </>
  );
}
