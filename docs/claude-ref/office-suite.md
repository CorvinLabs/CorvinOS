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

"Delete" in an app moves to the trash; deleting for good is only possible from the trash and only by a person.

## Rules

- Audit `office.*`, `sheets.*`, `documents.*`, `slides.*`: ids, counts, versions, hashes; never names or content.
- GDPR Art. 17: handlers `L-documents`, `L-slides`, `L-office` cover `office/` and the old folders.
- Tenant backup mirrors `office/` (`routes/tenant_backup.py::_TENANT_DIRS`; the restore script of the backup
  repository must list it too).
- A new app that stores files puts them under `office/` and registers its kind in `service.STORES`.

## Tests

`core/console/tests/test_office_e2e.py` (every route, across the apps, and the agent tools),
`web-next/tests/e2e-fresh/office-suite.spec.ts` (browser, fresh install, all four apps and the storage).
