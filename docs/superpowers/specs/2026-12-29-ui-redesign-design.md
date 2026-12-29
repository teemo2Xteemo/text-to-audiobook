# New UI: prepare, make, listen

Date: 2026-12-29 · Issue: #58 · Status: implemented

## Intent

The old page showed everything at once: the form, the progress, the chapters, and the files. The new UI has one screen for each stage. The chapter list is the main column while a book is made and played.

| Stage | Screen |
| --- | --- |
| Prepare | ![Start](2026-12-29-ui-redesign/start.png) |
| Being made | ![Running](2026-12-29-ui-redesign/running.png) |
| Some chapters failed | ![Failed](2026-12-29-ui-redesign/failed.png) |
| Ready, on a phone, dark | ![Ready](2026-12-29-ui-redesign/phone-ready.png) |

## Decisions

- **Your audiobooks.** The API has no endpoint that lists jobs, so the browser keeps the last 20 job ids and names in `localStorage` (`audiobook_studio_library`). A job that the server no longer has (404) leaves the list. Another browser does not see it.
- **One player.** A single `<audio>` plays chapters, the joined track, and the next ready chapter. It keeps playing across pages of a long book.
- **Voices.** `GET /api/capabilities` returns `gender` and `description` for each voice. Both are empty when the provider does not say, and the UI then shows only the name.
- **Making a ready chapter again asks first**, because the new recording replaces the old one.
- **Theme.** The system setting counts until the user picks light or dark.
- **Fonts** (Literata, Be Vietnam Pro, both OFL) are bundled. The page loads nothing from other hosts.
- **Native controls.** Selects, radios, ranges, and dialogs are the browser's own, for keyboard and screen reader support.
- **The story stays in the form** while another job is open, and after a job made from it fails. After a job that worked it is cleared; the settings stay.
- **No cancel button**, because the API cannot cancel a job.

## Not included

- A server-side job list, accounts, or sync between devices.
- Translating the UI itself. The copy stays English.
