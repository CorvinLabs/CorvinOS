# Office suite: Documents, Sheets, Slides, Paint, Mail & Calendar

Documents, Sheets, Slides and Paint share one storage per tenant; Mail & Calendar attaches from it and saves into it.
All five are installed with CorvinOS (`default_plugins.yaml`, `required: true`). Design: Corvin-Knowledge NOTE-0040.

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

## Mail and Calendar (plugin `mail`)

One sidebar page with two tabs and the agent's chat. Protocols (IMAP, SMTP, MIME, iCalendar) are the plugin's
`src/mail`; accounts, drafts, the calendar and every rule are `core/mail/host.py`; routes are
`routes/mail_api.py` (`/v1/console/mail`); the agent tool is `assistant.mail`. Data lives in
`<tenant>/office/mail/`; passwords and private calendar addresses in the tenant's secret vault. Messages are not
mirrored. Design: Corvin-Knowledge NOTE-0041.

- **Sending:** only `POST /mail/drafts/{id}/send` (session + CSRF + draft version + the `digest` of the release
  card, which covers sender, recipients, subject, text, attachments and invitation). The SMTP envelope is exactly
  the recipient list of the card. The card links every file, names those the agent added with their origin, shows
  the repeat rule and the guests' names of an invitation and counts invisible characters. A connection that breaks while sending leaves the draft marked `interrupted`.
- **Server settings** travel with the password in the vault; a changed `accounts.json` cannot redirect it.
  `office/mail/` itself is not yet a path-gate protected tree. The agent
  tool has no send action, attaches files of its own chat only (not by path from `office/` or another chat) and, on a
  messenger, works only in the owner's private chat (`CORVIN_SENDER_ROLE`; Discord, Telegram and Slack
  direct messages. WhatsApp, e-mail and scheduled bridge tasks do not say that a chat is private, so mail is refused there). `path_gate` refuses shell calls
  of the worker to `/v1/console/mail/*`. **Limit:** none of this stops a program the worker writes and runs as the same
  OS user: `auth/local-login` gives any local process a session. That needs OS-level isolation of the worker.
- **Mail text is third-party data:** handed to the model with a notice; HTML is converted to text server-side;
  attachments are only ever downloaded. Headers are cut at 8 KB (recipients and references 256 KB), a mail inside a mail is one
  attachment, and a structure built to exhaust the reader is not taken apart. A message number is only used with the
  folder numbering (UIDVALIDITY) it was listed with.
- **Calendar:** what the agent creates is `proposed` until the person accepts it. An invitation replaces only an event
  that came from the same organiser. A repeat rule with unsupported parts (BYWEEKNO, BYYEARDAY, BYHOUR ...) shows its
  first day and a notice, never wrong days.
- **Erasure:** drafts (any spelling), events, subscriptions with their address, and an account that is the subject's
  with its password and drafts.
- **Consent:** `pii_risk: high`, so the plugin is installed with CorvinOS but never auto-enabled.
- **Audit:** `mail.*` events carry ids and counts, never addresses, subjects or text.
- **Not supported:** OAuth (Microsoft 365, Outlook.com), CalDAV, push, rules, scheduled sending.
- **Tests:** `core/console/tests/test_mail_e2e.py` and `test_mail_review.py` against `mail_fake_server.py`; the
  plugin's `tests/`; in a browser `npx playwright test -c playwright.mail.config.ts` (web-next, after a build;
  `CORVIN_E2E_MARKETPLACE` names the Marketplace checkout). Not tested against a real provider.

## Tests

`core/console/tests/test_office_e2e.py` (every route, across the apps, and the agent tools), `test_office_review_2026_12_29.py`,
`web-next/tests/unit/office-pages.test.tsx`,
`web-next/tests/e2e-fresh/office-suite.spec.ts` (browser, fresh install, the storage apps and the storage).
