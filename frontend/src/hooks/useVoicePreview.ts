import { useCallback, useEffect, useRef, useState } from "react";

import { previewTts, toApiError } from "../api/client";
import type { TTSPreviewPayload } from "../api/types";
import { friendlyError } from "../lib/jobUi";

type PreviewState = { voice: string; phase: "loading" | "playing" } | null;

/** One voice sample at a time. Starting another one, or leaving the page, stops it. */
export function useVoicePreview() {
  const [state, setState] = useState<PreviewState>(null);
  const [error, setError] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  const request = useRef(0);

  const stop = useCallback(() => {
    request.current += 1;
    audio.current?.pause();
    audio.current = null;
    setState(null);
  }, []);

  useEffect(() => stop, [stop]);

  const listen = useCallback(
    async (payload: TTSPreviewPayload) => {
      stop();
      const id = request.current;
      setError(null);
      setState({ voice: payload.voice, phase: "loading" });
      try {
        const sample = await previewTts(payload);
        if (request.current !== id) {
          return;
        }
        const player = new Audio(`data:${sample.mime_type};base64,${sample.audio_base64}`);
        // The engine may ignore the speed. Loading resets playbackRate to the default rate.
        player.defaultPlaybackRate = sample.playback_rate ?? 1;
        player.playbackRate = sample.playback_rate ?? 1;
        player.onended = () => request.current === id && stop();
        audio.current = player;
        setState({ voice: payload.voice, phase: "playing" });
        await player.play();
      } catch (cause) {
        if (request.current !== id) {
          return;
        }
        stop();
        const { error_type: type, message } = toApiError(cause);
        setError(
          cause instanceof DOMException
            ? "The browser could not play this sample."
            : friendlyError(type, message).summary,
        );
      }
    },
    [stop],
  );

  return { state, error, listen, stop };
}
