import type { AnalyzeResponse } from "../api/types";
import { UNKNOWN_LANGUAGE } from "../lib/constants";
import { countLabel, languageDisplayName } from "../lib/jobUi";
import { Note } from "./Note";

const CHAPTER_PREVIEW_LIMIT = 50;

const KIND_LABELS: Record<string, string> = { preface: "Preface", volume: "Volume" };

type StoryCheckProps = {
  analysis: AnalyzeResponse | null;
  analyzing: boolean;
  error: string | null;
  characters: number | null;
  /** The size of the chosen file. Pasted text has none. */
  fileSize: string | null;
  /** Languages that can be chosen. The server may detect others. */
  languages: readonly string[];
  /** True while the user has not said which language it is. */
  askLanguage: boolean;
  onConfirmLanguage: (language: string) => void;
};

/** What the server found in the story, to check before anything is made. */
export function StoryCheck({
  analysis,
  analyzing,
  error,
  characters,
  fileSize,
  languages,
  askLanguage,
  onConfirmLanguage,
}: StoryCheckProps) {
  if (error && !analyzing) {
    return (
      <Note title="The story could not be checked" tone="error">
        <span>{error}</span>
      </Note>
    );
  }
  if (!analysis) {
    return analyzing ? (
      <p role="status" className="hint">
        Checking your story…
      </p>
    ) : null;
  }

  const candidates = analysis.candidates.filter(({ language }) => languages.includes(language));
  const listed = analysis.chapters_preview.slice(0, CHAPTER_PREVIEW_LIMIT);
  const found = analysis.chapters_span_count ?? analysis.chapters_preview.length;
  const facts = [
    countLabel(analysis.chapters_count, "chapter"),
    ...(characters === null ? [] : [countLabel(characters, "character")]),
  ];

  return (
    <section className="story-check" aria-label="About your story" aria-busy={analyzing}>
      <p>
        {analysis.language === UNKNOWN_LANGUAGE
          ? "The language is not clear. There are "
          : `Looks like ${languageDisplayName(analysis.language)} (${Math.round(analysis.confidence * 100)}% sure), with `}
        {facts.join(" and ")}.{" "}
        <span className="hint">
          Text encoding {analysis.encoding.toUpperCase()}
          {fileSize ? `, ${fileSize}` : ""}.
        </span>
      </p>

      {askLanguage ? (
        <Note
          title="Which language is this story in?"
          actions={candidates.map(({ language, confidence }) => (
            <button
              key={language}
              type="button"
              className="button"
              onClick={() => onConfirmLanguage(language)}
            >
              {languageDisplayName(language)} ({Math.round(confidence * 100)}%)
            </button>
          ))}
        >
          <span>
            {analysis.confidence < 0.7
              ? "The text could be in more than one language."
              : "The text is too short to be sure."}
            {candidates.length === 0 ? " Choose it under “Story is in”." : ""}
          </span>
        </Note>
      ) : null}

      {analysis.chapter_detection_uncertain ? (
        <Note title="Check the chapter list">
          <span>The chapter breaks in this story were hard to find.</span>
        </Note>
      ) : null}

      {listed.length > 1 || analysis.chapter_detection_uncertain ? (
        <details open>
          <summary>{countLabel(found, found === analysis.chapters_count ? "chapter" : "section")} found</summary>
          <div className="sheet">
            <ol className="found-chapters" aria-label="Chapters found">
              {listed.map((chapter, index) => {
                const kind = KIND_LABELS[chapter.kind ?? ""];
                const title = chapter.title.trim();
                return (
                  <li key={chapter.ordinal ?? chapter.index}>
                    <span className="chapter-number">{chapter.ordinal ?? index + 1}</span>
                    <span className="chapter-title">{title || kind || "Untitled"}</span>
                    <span className="found-meta">
                      {title && kind ? `${kind}, ` : ""}
                      {countLabel(chapter.char_count, "character")}
                    </span>
                  </li>
                );
              })}
            </ol>
          </div>
          {found > listed.length ? (
            <p className="hint">
              Showing the first {listed.length} of {found}.
            </p>
          ) : null}
        </details>
      ) : null}
    </section>
  );
}
