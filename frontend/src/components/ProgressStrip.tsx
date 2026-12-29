import type { ChapterListItem, JobStatusResponse } from "../api/types";
import { computeProgressPercent } from "../lib/jobUi";

function partsDone(item: ChapterListItem, job: JobStatusResponse): number {
  if (item.status !== "generating" || job.status !== "generating_audio") {
    return 0;
  }
  const size = item.chunk_last - item.chunk_first + 1;
  return Math.min(size, Math.max(0, job.chunk_current - item.chunk_first + 1)) / size;
}

/** One block for each chapter, as wide as it is long. Other jobs get one plain bar. */
export function ProgressStrip({
  job,
  chapters,
}: {
  job: JobStatusResponse;
  chapters: readonly ChapterListItem[];
}) {
  const total = job.chapters_total ?? 0;
  const ready = job.chapters_ready ?? 0;
  const failed = job.chapters_failed ?? 0;
  const making = job.status === "generating_audio" || job.status === "merging";
  const ended = job.status === "failed" || job.status === "completed";
  // A retry waits in the queue with its finished chapters.
  const byChapter = total > 1 && (making || ended || ready > 0);

  if (!byChapter) {
    const percent = computeProgressPercent(job.status, job.chunk_current, job.chunk_total);
    return (
      <div
        className="bar"
        role="progressbar"
        aria-label="Progress"
        aria-valuenow={percent}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div style={{ width: `${percent}%` }} />
      </div>
    );
  }

  const label = `${ready} of ${total} chapters ready${failed > 0 ? `, ${failed} failed` : ""}`;
  if (chapters.length !== total) {
    return (
      <div className="bar" role="img" aria-label={label}>
        <div style={{ width: `${(ready / total) * 100}%` }} />
        <div className="bar-failed" style={{ width: `${(failed / total) * 100}%` }} />
      </div>
    );
  }
  return (
    <div className="strip" role="img" aria-label={label}>
      {chapters.map((item) => (
        <div
          key={item.ordinal}
          className={`strip-block strip-${item.status}`}
          style={{ flexGrow: Math.max(1, item.chunk_last - item.chunk_first + 1) }}
        >
          <div style={{ width: `${partsDone(item, job) * 100}%` }} />
        </div>
      ))}
    </div>
  );
}
