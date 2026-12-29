import { useEffect, useState } from "react";

import type { PlayerState } from "../hooks/usePlayer";
import { formatClock } from "../lib/jobUi";
import { Icon } from "./Icon";

const RATES = [0.75, 1, 1.25, 1.5, 2] as const;

export function Player({ player, bookName }: { player: PlayerState; bookName: string }) {
  const { audioRef, track, playing, setPlaying, failed, setFailed, notice, toggle, move } = player;
  const [now, setNow] = useState(0);
  const [length, setLength] = useState(0);
  const [rate, setRate] = useState(1);

  useEffect(() => {
    setNow(0);
    setLength(0);
  }, [track]);

  if (!track) {
    return null;
  }

  const inBook = track.ordinal !== null;
  // Most titles already say which chapter it is.
  const title =
    inBook && !track.title.includes(String(track.ordinal))
      ? `${track.ordinal}. ${track.title}`
      : track.title;

  return (
    <section className="player" aria-label="Player">
      <audio
        ref={audioRef}
        src={track.src}
        aria-label="Audiobook audio"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onTimeUpdate={(event) => setNow(event.currentTarget.currentTime)}
        onLoadedMetadata={(event) => {
          // A new source resets the rate.
          event.currentTarget.playbackRate = rate;
          setLength(event.currentTarget.duration);
        }}
        onDurationChange={(event) => setLength(event.currentTarget.duration)}
        onEnded={() => {
          setPlaying(false);
          if (inBook) {
            void move(1);
          }
        }}
        onError={() => {
          setPlaying(false);
          setFailed(true);
        }}
      />
      <div className="player-inner">
        <div className="player-title">
          <span className="player-track">{title}</span>
          {failed ? (
            <span role="alert" className="error-text">
              The browser could not play this audio file.
            </span>
          ) : notice ? (
            <span role="status">{notice}</span>
          ) : (
            <span className="player-book">{inBook ? bookName : "Whole audiobook"}</span>
          )}
        </div>
        <div className="player-controls">
          {inBook ? (
            <button
              type="button"
              className="icon-button player-previous"
              aria-label="Previous chapter"
              onClick={() => void move(-1)}
            >
              <Icon name="prev" />
            </button>
          ) : null}
          <button
            type="button"
            className="play-button"
            aria-label={playing ? "Pause" : "Play"}
            onClick={toggle}
          >
            <Icon name={playing ? "pause" : "play"} size={22} />
          </button>
          {inBook ? (
            <button
              type="button"
              className="icon-button"
              aria-label="Next chapter"
              onClick={() => void move(1)}
            >
              <Icon name="next" />
            </button>
          ) : null}
          <select
            aria-label="Playback speed"
            value={rate}
            onChange={(event) => {
              const next = Number(event.target.value);
              setRate(next);
              if (audioRef.current) {
                audioRef.current.playbackRate = next;
              }
            }}
          >
            {RATES.map((value) => (
              <option key={value} value={value}>
                {value}×
              </option>
            ))}
          </select>
        </div>
        <div className="player-position">
          <span>{formatClock(now * 1000)}</span>
          <input
            type="range"
            aria-label="Position"
            aria-valuetext={`${formatClock(now * 1000)} of ${formatClock(length * 1000)}`}
            min={0}
            max={Number.isFinite(length) && length > 0 ? length : 0}
            step={1}
            value={now}
            onChange={(event) => {
              const next = Number(event.target.value);
              setNow(next);
              if (audioRef.current) {
                audioRef.current.currentTime = next;
              }
            }}
          />
          <span>{formatClock((Number.isFinite(length) ? length : 0) * 1000)}</span>
        </div>
      </div>
    </section>
  );
}
