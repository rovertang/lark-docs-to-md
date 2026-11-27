---
name: lark-docs-to-md
description: "Export Feishu/Lark Docx and Wiki documents to Markdown with images, and Sheets to Excel or CSV. Supports single links, batch lists, recursive linked documents and whole wiki spaces with legacy docs and attachments. Includes a local web UI. Use for /docx/, /wiki/, /sheets/ URLs or wiki space IDs, 飞书文档下载, 知识库导出, 电子表格导出 Excel, 批量下载飞书文档."
metadata:
  short-description: "Export Lark documents to Markdown and Sheets to Excel"
  version: "1.3.0"
license: MIT
---

# Lark Docx to Markdown

Export Feishu/Lark Docx and Wiki pages to offline Markdown plus local images,
and spreadsheets to Excel or CSV, by
driving the local `lark-cli`. Everything runs through the scripts bundled in this
skill directory; there is no build step and no third-party Python package.

## Prerequisites

Run the environment check first. It reports Python, `lark-cli`, the login state,
and the exact command to fix anything missing:

```bash
python3 scripts/check_env.py            # human-readable report
python3 scripts/check_env.py --json     # machine-readable report (exit 0 = ready)
```

Interpret the exit code: `0` ready, `1` login required, `2` prerequisite missing.

If the report says `not_configured`, run `lark-cli config init --new` and let the user finish browser setup. Then guide the user through the device flow:

```bash
python3 scripts/check_env.py --login                # prints URL + QR, then waits
python3 scripts/check_env.py --login --no-wait      # print URL + QR, end your turn
python3 scripts/check_env.py --device-code <code>   # finish after the user confirms
```

Never print, copy, or store access tokens. The device code expires after about
10 minutes; rerun `--login` for a fresh URL. If `lark-cli` is missing entirely,
install it with `npm install -g @larksuite/cli` (Node 18+).

## Run

All commands are relative to this skill directory; resolve it before running.

One document, no recursion (default and safest):

```bash
python3 scripts/download_docx_tree.py "<docx-wiki-or-sheets-url>" --output-dir "<dir>"
```

Recursive: also download Docx/Wiki/Sheets documents linked or cited from the page:

```bash
python3 scripts/download_docx_tree.py "<docx-wiki-or-sheets-url>" --output-dir "<dir>" --recursive
```

Several independent URLs (same as the web UI's list mode, no recursion). Copy `scripts/document_urls.example.txt` to a local URL list and fill it with authorized links:

```bash
python3 scripts/batch_download.py --urls-file "<urls.txt>" --output-dir "<dir>"
```

A whole wiki space (knowledge base), when the user names a space rather than a
single page. This walks the wiki node tree, mirrors the classification hierarchy
on disk, and exports every node type it can (`docx` to Markdown plus local
images, legacy `doc` as plain text, `sheet` to Excel by default (CSV optional),
attachments original-first, everything else listed as unsupported):

```bash
python3 scripts/download_wiki_space.py --space-id "<SPACE_ID>" --output-dir "<dir>"
python3 scripts/download_wiki_space.py --space-id "<SPACE_ID>" --node-token "<wikcn...>" -o "<dir>"
python3 scripts/download_wiki_space.py --space-id "<SPACE_ID>" --dry-run    # plan only
```

Useful options for the space export: `--attachments original|preview|skip`
(default `original`), `--workers N` (default 4; higher values cause intermittent
API failures), `--resume` (reuse `state.json` and skip finished nodes),
`--flat`, `--max-nodes N`, `--types a,b,c`, `--doc-host HOST`, `--lark-cli PATH`.
The space export writes `<output-dir>/<space name>/` with `_INDEX.md` (tree plus
status badges), `_failures.md` (failed / degraded / empty / unsupported /
skipped), `_manifest.json`, `_manifest.csv` (UTF-8 with BOM, so Excel opens
Chinese correctly) and `state.json` when `--resume` is used. Workbooks become one .xlsx containing all sub-sheets, including hidden ones.
With `--sheet-format csv` each visible sub-sheet becomes a CSV
(`<doc>__<sheet name>.csv`); the manifest retains the sub-sheet mapping. The reported file counts and sizes cover images and
attachments, not just the node products. `--resume` without an existing
`state.json` cannot skip anything and now says so explicitly.

Web UI, when the user prefers a browser and wants to click through the download.
It offers both modes - a list of document URLs, or one whole wiki space by
`space_id` (with attachments, workers, resume and flat toggles):

```bash
python3 web/lark_download_web.py            # prints http://127.0.0.1:8765/
python3 web/lark_download_web.py --open --port 9000
```

The web service binds `127.0.0.1` by default, keeps every job in memory, streams the
child-process log to the page, lists and previews the generated files, and offers
a ZIP of the results. The service has no built-in authentication. Use an authenticated access layer for remote deployments.

Output always lands in `<output-dir>/<root-token>/` with the document title as
the Markdown or Excel filename, `assets/` (or `assets/<token>/` when recursive) for
images, and `_download-manifest.json` for the machine-readable result.

Useful options: `--retries N` (default 2), `--timeout SECONDS` (default 120),
`--max-docs N` (recursive safety cap, 0 = unlimited), `--identity user|bot`
(default `user`), `--lark-cli PATH` (or `$LARK_CLI`).

## Export spreadsheets

```bash
python3 scripts/download_docx_tree.py "<sheets-or-wiki-url>" -o "<dir>"
python3 scripts/download_docx_tree.py "<sheets-or-wiki-url>" -o "<dir>" --sheet-format both
python3 scripts/verify_xlsx_vs_feishu.py --url "<sheets-or-wiki-url>" --xlsx "<file.xlsx>"
```

Document, batch and space export accept `--sheet-format xlsx|csv|both` (default
xlsx) and `--no-sheet-images`. The Web UI offers the same options and downloads
.xlsx files directly. Sheets use read-only workbook metadata, cells, structure,
floating-image and media-preview APIs. Authorize with
`python3 scripts/check_env.py --login --domain docs,wiki,drive,sheets`.
Required spreadsheet scopes are `sheets:spreadsheet.meta:read`,
`sheets:spreadsheet:read`, `wiki:node:retrieve` (for wiki links), and
`docs:document.media:download` (for image previews).

Excel contains values, formula caches, styles, hyperlinks, notes, merges,
frozen panes, hidden rows/columns/sheets and images. Simple list validation
is supported. Charts, pivot tables, filters, groups and conditional formatting
are omitted. Rich text with multiple links is flattened to cell text, and
complex dropdowns may be omitted with a warning. Default-height image rows
may be expanded up to 60 pixels. Sheet names are sanitized for Excel and
all-hidden workbooks retain one visible sheet.

## Report

- Give the absolute output directory, how many documents and images were
  downloaded, and every URL that failed.
- Exit code `0` means complete, `1` means incomplete, `2` means invalid input.
  Treat images that failed as incomplete output.
- Warnings never change the exit code. A document whose title could not be read
  is written under a fallback name (`未命名-<token[:8]>`, the same placeholder the
  space exporter uses) and logged as `[title-fallback]`;
  the title is rescued first from the wiki node (`wiki +node-get`) and then from
  `drive +inspect`, and `title_fallbacks[].source` records which one worked. A
  document whose exported body is blank is logged as `[empty]`. Both are recorded
  in the manifest and printed to stderr, and the run still exits `0`. Do not
  report either one as a failure.
- `scripts/download_wiki_space.py` has its own exit codes: `0` when the export completes, `1` when a node, image, CSV sub-sheet or walk failed, or `--max-nodes` stopped the walk early, `2` for invalid arguments or nothing walkable. Read `_failures.md` and
  `_manifest.json` before claiming a full archive.
- Read `_download-manifest.json` when the user needs source-to-file mappings or
  failure reasons; it records `failures`, `image_failures`, `documents[]`
  (each with `status: "ok"|"empty"|"partial"`, `empty`, `title_fallback`),
  `title_fallbacks`, `empty_documents`, and the legacy aliases `title_failures`
  / `title_failed_count`.
- Do not claim a full archive when a document failed: descendants reachable only
  through that document were never discovered.
- Prefer `--recursive` only when the user asked for linked/cited documents; it
  can pull in a large graph and each child enforces its own permissions.

## References

- `references/agent-install.md` - where each agent (Codex, Claude Code, DSH,
  OpenClaw, Hermes) expects this skill and how to install it. Read when the user
  asks to install, move, or share the skill.
- `references/troubleshooting.md` - login, permission, image, Windows/PowerShell
  and WSL failure modes with the matching fix. Read when a run fails.
- `references/output-format.md` - how Feishu XML is converted (titles, bold
  spacing, callouts, citations, manifest fields, the space-export layout). Read
  when the user questions the Markdown formatting or the manifest keys.
