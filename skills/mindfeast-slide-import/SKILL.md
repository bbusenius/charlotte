---
name: mindfeast-slide-import
description: Import one already-created MindFeast slide directly onto a student's tablet over LAN HTTP, without folder sync. Use when the user asks to import a slide, import a slide over HTTP, or push one specific slide to the tablet without syncing the slide folder. Do not use for plain requests to sync slides, push slides, update the tablet, or refresh MindFeast; use mindfeast-slide-sync for those. Reads per-student mindfeast.remote_url and mindfeast.remote_token from students.yaml, POSTs to <remote_url>/api/slides/import, and never prints the token.
argument-hint: "[student name|slug|alias] --slide PATH [--image PATH] [--id SLUG] [--select-next] [--all] [--dry-run] [--timeout SECONDS]"
---

# MindFeast Slide Import

Import one already-created slide onto a MindFeast Lock Screen tablet over LAN HTTP.

Use this skill when the user asks to import a slide, or to push one slide to the tablet without folder sync. Do not create slides in this skill. If the user also asks to create the slide, build and validate it with `mindfeast-slide-builder` first. To show a slide now, use `mindfeast-slide-trigger`, and only when the user asks for that.

Plain requests to sync slides, push the slide folder, update the tablet, or refresh MindFeast belong to `mindfeast-slide-sync`. That skill tells the tablet to refresh its whole SMB or Dropbox slide set. This skill sends one slide, which the tablet stores in a private set apart from the synced slides:

- Folder sync never changes or deletes an imported slide.
- An id belongs to one set. Import rejects an id that a slide from another source already uses. Folder sync skips a folder whose id matches an imported slide, and reports it.
- Importing the same id again replaces the text and the image. If the new import has no image, the tablet deletes the old one.
- The tablet keeps the 50 most recently imported slides and deletes older ones.

## Student Config

Read `students.yaml` at runtime. Resolve the student by slug, `display_name`, or `aliases`. Never hard-code names, paths, URLs, or tokens.

This skill uses the same config as sync and trigger:

```yaml
mindfeast:
  remote_url: http://192.0.2.10:8787
  remote_token: "token from MindFeast remote settings"
```

`remote_url` is the base MindFeast remote URL, including scheme, host, and port, with no path or token fragment. `remote_token` is the required bearer token. Never print the token. Do not use `agent_alarm.remote_*`.

## Workflow

1. Parse the prompt for a student name, slug, or alias, the slide path, and any of `--image`, `--id`, `--select-next`, `--all`, `--dry-run`, and timeout.
2. If a student is named, import only to that student's tablet. Use `--all` only when the user asks for every tablet. It sends the slide to every student with both remote fields set. If the user names neither, ask which tablet.
3. Find the slide. It can be a package directory that contains `slide.md`, the `slide.md` file itself, or another Markdown file.
4. Use the helper script from the repo root:

```bash
.venv/bin/python skills/mindfeast-slide-import/scripts/import_slide.py \
  --student <student-slug-or-name> \
  --slide <slide-dir-or-markdown>
```

To make the slide the next one shown, add `--select-next`. This also turns the slide's Active setting on. It does not show the slide now.

To check the slide and the config without POSTing, add `--dry-run`. It does not contact the tablet.

To import several slides, run the helper once per slide, in order. If an import is slow, wait for its result rather than starting another.

## Import Contract

The endpoint requires MindFeast Lock Screen 1.4.0 or later. Always use the helper. A hand-written `curl` command can expose the token.

The helper normalizes the import endpoint:

- Strip trailing slash from `remote_url`.
- Append `/api/slides/import`.
- POST once with `Authorization: Bearer <remote_token>` and a `multipart/form-data` body that has a `Content-Length`.

The body has these parts:

| Part | Sent | Content |
| --- | --- | --- |
| `markdown` | Always | The slide file, unchanged. UTF-8, not blank, at most 64 KiB. Markdown without frontmatter becomes a plain-text informational slide. |
| `image` | When the slide has one | `--image` when given, otherwise the package image. JPEG, PNG, or WebP, at most 10 MiB and 80 million pixels. |
| `id` | When known | `--id`, otherwise the frontmatter `id`, otherwise the package directory name. The tablet changes it to lowercase `a-z`, `0-9`, `_`, and `-`, at most 64 characters. When no id is sent, the tablet generates a UUID. |
| `selectNext` | Always | `true` with `--select-next`, otherwise `false`. |

The helper checks the slide before it POSTs and reports `status: rejected` when the endpoint cannot accept it:

- Narration and conversation slides, and any slide with an `audio`, `script`, `passage`, or `context` file.
- Question, essay, and gratitude slides without an image.
- Slides whose frontmatter names an image that is missing.

Folder sync can carry the first group. Suggest `mindfeast-slide-sync`, but do not run it unless the user asks.

## Failures

Do not retry automatically, and do not fall back to folder sync unless the user asks to sync.

| Result | Meaning |
| --- | --- |
| 400 | The tablet rejected the slide, the upload stalled, or a slide from another source already uses the id. Do not make up a new id. |
| 401 | The token is wrong. Do not try another student's token. |
| 403 | The tablet does not accept this runtime's address as local. |
| 404 | This Lock Screen version has no slide import. |
| 413 | The markdown, the image, or the whole body is too large. |
| 500 | The tablet could not store the slide. |
| Read timeout | The tablet may have stored the slide anyway. Report the id that was sent. |

## Delivery

Report:

- Student display name or slug.
- Endpoint host and path only, not the token.
- Slide path and the id that was sent.
- Whether the import was rejected locally, checked with `--dry-run`, completed, or failed.
- HTTP status and response message when available.
- `imported_id`, `has_image`, and `selected_next` from a completed import. Use `imported_id` for later imports of the same slide.

After a completed import, say that the slide is in the tablet's imported set, not in its SMB or Dropbox set. If Docker or network access blocks the request, report the connection error without guessing that the tablet stored the slide.
