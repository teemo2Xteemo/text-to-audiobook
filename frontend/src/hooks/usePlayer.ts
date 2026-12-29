import { useCallback, useEffect, useRef, useState } from "react";

import { getChapters } from "../api/client";
import type { ChapterListItem } from "../api/types";
import { chapterSrc, chapterTitle } from "../lib/chapters";
import { PAGE_SIZE } from "./useChapters";

/** ``ordinal`` is null when the track is the whole audiobook. */
export type Track = { src: string; title: string; ordinal: number | null };

function toTrack(item: ChapterListItem): Track | null {
  const src = chapterSrc(item, false);
  return src ? { src, title: chapterTitle(item), ordinal: item.ordinal } : null;
}

/** The nearest chapter that can be played before or after ``ordinal``. Null at the end. */
async function findNeighbour(
  jobId: string,
  ordinal: number,
  total: number,
  direction: 1 | -1,
): Promise<Track | null> {
  if (direction === 1) {
    for (let offset = ordinal; offset < total; offset += PAGE_SIZE) {
      const { items } = await getChapters(jobId, { offset, limit: PAGE_SIZE });
      const track = items.map(toTrack).find(Boolean);
      if (track) {
        return track;
      }
    }
    return null;
  }
  for (let end = ordinal - 1; end > 0; end -= PAGE_SIZE) {
    const offset = Math.max(0, end - PAGE_SIZE);
    const { items } = await getChapters(jobId, { offset, limit: end - offset });
    const track = items.map(toTrack).filter(Boolean).pop();
    if (track) {
      return track;
    }
  }
  return null;
}

/** The one player of the page. */
export function usePlayer(jobId: string, chaptersTotal: number) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [track, setTrack] = useState<Track | null>(null);
  const [playing, setPlaying] = useState(false);
  const [failed, setFailed] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const moves = useRef(0);

  const start = useCallback((next: Track) => {
    moves.current += 1;
    setFailed(false);
    setNotice(null);
    setTrack(next);
  }, []);

  useEffect(() => {
    if (track) {
      // The browser may refuse to start sound. The player is then on screen to press.
      void audioRef.current?.play()?.catch(() => undefined);
    }
  }, [track]);

  const toggle = useCallback(() => {
    const audio = audioRef.current;
    if (!audio) {
      return;
    }
    if (audio.paused) {
      if (failed) {
        // An element that failed stays failed until it loads again.
        setFailed(false);
        audio.load();
      }
      void audio.play()?.catch(() => undefined);
    } else {
      audio.pause();
    }
  }, [failed]);

  const playChapter = useCallback(
    (item: ChapterListItem) => {
      const next = toTrack(item);
      if (!next) {
        return;
      }
      // A chapter made again has a new address, but the button still pauses the old sound.
      if (track?.src === next.src || (playing && track?.ordinal === next.ordinal)) {
        toggle();
      } else {
        start(next);
      }
    },
    [playing, start, toggle, track],
  );

  const move = useCallback(
    async (direction: 1 | -1) => {
      if (!track?.ordinal) {
        return;
      }
      moves.current += 1;
      const id = moves.current;
      try {
        const next = await findNeighbour(jobId, track.ordinal, chaptersTotal, direction);
        if (moves.current !== id) {
          return;
        }
        if (next) {
          start(next);
        } else {
          setNotice(direction === 1 ? "No later chapter is ready." : "No earlier chapter is ready.");
        }
      } catch {
        if (moves.current === id) {
          setNotice("Could not load the next chapter.");
        }
      }
    },
    [chaptersTotal, jobId, start, track],
  );

  return {
    audioRef,
    track,
    playing,
    setPlaying,
    failed,
    setFailed,
    notice,
    start,
    toggle,
    playChapter,
    move,
  };
}

export type PlayerState = ReturnType<typeof usePlayer>;
