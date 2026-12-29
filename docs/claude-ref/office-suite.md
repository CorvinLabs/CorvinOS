# Office suite: one storage, four apps

Documents, Sheets, Slides and Paint share one storage per tenant. Design: Corvin-Knowledge NOTE-0040.

## Where files live

```
<tenant_home>/office/
  documents/<id>/document.json    Documents (plugin documents, core/documents)
  slides/<id>/deck.json           Slides    (plugin slides, core/slides)
  sheets/<id>/workbook.json       Sheets    (plugin sheets, core/sheets)
  files/<id>/{meta.json, blob}    uploads
  index.json                      folders, stars, trash
<tenant_home>/canvases/project/paint/<id>/   Paint drawings, listed by reference
```

`<tenant_home>/documents` and `/slides` of older installs are moved into `office/` on first use
(`core/office/paths.py`).

## One door

`core/office/service.py` is what the Storage page (`/v1/console/office/*`, `routes/office_api.py`), the apps and the
agent tool `assistant.files` use: list, search, folders, move, star, rename, copy, trash, restore, delete for good,
upload, download, `open_in` (convert for another app), `insert` (take content into a document or a deck),
`refresh_links`.

| From | To | Result |
|---|---|---|
| sheet range | document | linked table (`source {wb_id, sheet_id, range}`), refreshable |
| sheet range or chart | slide; chart into a document | picture |
| drawing, PNG/JPEG | document, slide | drawing or picture |
| chart, picture | Paint | new drawing |
| `.docx` / `.xlsx` / `.csv` / `.pptx` upload | Documents / Sheets / Slides | imported file |
| document tables | Sheets | new workbook |

"Delete" in an app - Paint included - moves to the trash; deleting for good is only possible from the trash and only
by a person. A blank drawing is in no list, so it goes at once.

A linked table holds at most 200 rows and 20 columns; `insert` returns a `note` that says what was left out. Cell text
is written literally (`documents` engine `inline.literal`) and read back plain. A link names a fixed range: rows
inserted above it in the workbook do not move it.

## Rules

- Audit `office.*`, `sheets.*`, `documents.*`, `slides.*`: ids, counts, versions, hashes; never names or content.
- `index.json` that cannot be read is copied to `index.damaged-<time>.json` before a new one is written.
- GDPR Art. 17: handlers `L-documents`, `L-slides`, `L-office` cover `office/` and the old folders. They read what a
  file says (JSON texts, office XML with words split over runs, UTF-16) including history and exports; one unreadable
  item never stops the rest, and files that cannot be searched (PDF, encrypted, damaged) are counted in the result
  (`not_erasable` when nothing else matched).
- Tenant backup mirrors `office/` and `canvases/` (`routes/tenant_backup.py::_TENANT_DIRS`; the restore script of the
  backup repository must list both too).
- The agent tools take files only from `sessions/`, `office/`, `canvases/` and `projects/`, never hidden ones.
- A new app that stores files puts them under `office/` and registers its kind in `service.STORES`.

## The pages

- `lib/use-office-file.ts`: which file is open (`?doc=`, `?wb=`, `?deck=` is used once), and one queue of saves whose
  older answers never replace newer ones.
- `components/office/LiveInput.tsx`: a field the agent may change at the same time.
- `components/sheets/SheetGrid.tsx`: only the rows in view are drawn; the page takes 10,000 rows and 200 columns.
- Documents shows unconfirmed changes on top of the server's state (`withPending`); a text the agent changed while a
  person was writing it is offered to the person, never overwritten unseen.
- `lib/dialogs.ts` instead of `window.prompt/confirm/alert`, which do nothing inside VS Code.
- `components/documents/Inline.tsx` and the plugin's `inline.py` are one grammar.

## Tests

`core/console/tests/test_office_e2e.py` (every route, across the apps, and the agent tools), `test_office_review_2026_12_29.py`,
`web-next/tests/unit/office-pages.test.tsx`,
`web-next/tests/e2e-fresh/office-suite.spec.ts` (browser, fresh install, all four apps and the storage).
