import type { ChapterListItem } from "../api/types";
import { apiBaseUrl } from "./env";
import { playerSrc } from "./jobUi";

export function chapterTitle(item: ChapterListItem): string {
  return item.title || item.title_source || `Chapter ${item.ordinal}`;
}

export function chapterSrc(item: ChapterListItem, download: boolean): string | null {
  if (!item.download_url) {
    return null;
  }
  const params = new URLSearchParams();
  if (download) {
    params.set("download", "1");
  }
  // A chapter that was made again has new audio behind the same address.
  if (item.generation && item.generation > 1) {
    params.set("v", String(item.generation));
  }
  const suffix = params.size > 0 ? `?${params.toString()}` : "";
  return playerSrc(apiBaseUrl(), `${item.download_url}${suffix}`);
}
