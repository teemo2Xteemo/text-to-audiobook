import { useEffect } from "react";

import type { Voice } from "../api/types";
import { useVoicePreview } from "../hooks/useVoicePreview";
import { voiceDisplayParts } from "../lib/jobUi";
import { RadioCard } from "./Fields";
import { Icon } from "./Icon";
import { Note } from "./Note";

type VoicePickerProps = {
  /** Stop a sample that plays, because the page shows something else. */
  silent: boolean;
  voices: readonly Voice[];
  value: string;
  onChange: (id: string) => void;
  /** Text to read as a sample. */
  sample: string;
  speed: number;
  engine: string;
  /** Shown when there is no voice to choose. */
  emptyText: string;
  onUseEdge?: () => void;
};

export function VoicePicker({
  silent,
  voices,
  value,
  onChange,
  sample,
  speed,
  engine,
  emptyText,
  onUseEdge,
}: VoicePickerProps) {
  const preview = useVoicePreview();
  const { stop } = preview;
  useEffect(() => {
    if (silent) {
      stop();
    }
  }, [silent, stop]);

  return (
    <fieldset className="group">
      <legend>Voice</legend>
      {voices.length === 0 ? <p className="hint">{emptyText}</p> : null}
      {voices.length > 0 ? (
        <div className="picks picks-scroll">
          {voices.map((voice) => {
            const { title, subtitle } = voiceDisplayParts(voice);
            const phase = preview.state?.voice === voice.id ? preview.state.phase : null;
            return (
              <RadioCard
                key={voice.id}
                name="voice"
                label={title}
                detail={subtitle}
                checked={voice.id === value}
                onChange={() => onChange(voice.id)}
              >
                <button
                  type="button"
                  className="listen-button"
                  aria-label={`${phase ? "Stop" : "Listen to"} ${title}`}
                  onClick={() => {
                    if (phase) {
                      preview.stop();
                      return;
                    }
                    onChange(voice.id);
                    void preview.listen({
                      text: sample,
                      voice: voice.id,
                      speed,
                      tts_engine: engine || undefined,
                    });
                  }}
                >
                  <Icon name={phase ? "stop" : "play"} size={18} />
                  {phase === "loading" ? "Loading…" : phase === "playing" ? "Stop" : "Listen"}
                </button>
              </RadioCard>
            );
          })}
        </div>
      ) : null}
      {preview.error ? (
        <Note
          title="This voice could not be played"
          tone="error"
          actions={
            onUseEdge ? (
              <button type="button" className="button" onClick={onUseEdge}>
                Use Edge
              </button>
            ) : null
          }
        >
          <span>{preview.error}</span>
        </Note>
      ) : null}
    </fieldset>
  );
}
