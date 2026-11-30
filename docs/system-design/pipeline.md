---
title: Pipeline
summary: Stages from source to Anki note, which command (add or sync) owns each, and what each stage reads from and writes to SQLite.
status: active
updated: 2026-11-30
---

# Pipeline

## Purpose

Shows the stages a source goes through on its way to Anki notes and which CLI command runs each one. The command split is decided in [0017](../decisions/0017-split-the-cli-into-add-and-sync.md). Read this before adding a stage, a command or a plug-in.

## Overview

```
add                                     sync
───────────────────────────────         ────────────────────────────────────────────────────────────
source ─► ingest ─► extract ─► SQLite ─► filter ─► rank ─► cap ─► pick ─► generate ─► push ─► SQLite
          (adapter) (extractors)         (dedupe,          (top   (one    (LLM,       (Anki-
                                          known)            N)     sent.)  cached)     Connect)

reextract: stored text ─► extract ─► SQLite
```

Everything left of SQLite is free and local apart from fetching. Everything right of it costs LLM calls or writes to Anki, and is bounded by the cap and previewed by `--dry-run`.

## `add`: ingest and extract

| Stage | Interface | Reads | Writes |
|---|---|---|---|
| Ingest | Source adapter (R5): news URL, local file | URL or path | Source row: reference, title, fetch time, content hash, text |
| Extract | Chunk extractor (R9): NVV in v1 | Source text | Candidate rows: chunk key, kind, sentence, context window, source. Status is tracked per chunk key, not per row ([0025](../decisions/0025-track-note-progress-per-chunk-key.md)) |

- A source already in the database is skipped unless `--force` is given (R6): a known URL before it is fetched, a known text after. `--force` fetches again and refreshes the stored source in place, updating its candidates by the `reextract` rules ([0042](../decisions/0042-recognise-known-sources-before-fetching-and-refresh-them-in-place.md)).
- A source that fails (blocked, paywalled, too little text) is reported and skipped; the others continue ([0013](../decisions/0013-fetch-articles-politely-without-bypassing-paywalls.md), [0014](../decisions/0014-keep-progress-when-a-run-fails-partway.md)).
- Each source is extracted outside any transaction and stored in its own unit of work.
- Output per source: number of chunks found and how many have keys not yet seen in the database. Details, including fetching and exit codes, are in [Ingest](ingest.md).

## `sync`: select, generate, push

A `sync` is one run: it gets a run ID ([0016](../decisions/0016-use-standard-python-tooling.md)) from the injected clock and ends with a run summary. The use case is `SyncService` in `application/sync.py`, wired by `bootstrap.sync_service`.

```
learn-german sync [--cap N] [--dry-run] [--retry-skipped]
```

### Preflight

Before anything costs money, in this order; each failure is fatal and exits 2 ([0046](../decisions/0046-check-settings-and-anki-before-selecting-and-keep-dry-runs-read-only.md)):

1. LLM provider known and its API key present, checked when `bootstrap` builds the provider, before the database is opened. A dry run needs it too. Nothing is sent yet.
2. Anki: a real run calls `ensure_setup`, which creates the deck and missing note types and fails on unreachable Anki or mismatched fields. A dry run calls only `check_available`; if Anki does not answer it warns on stderr and selects without the Anki filter.

### Stages

| Stage | Interface | What it does |
|---|---|---|
| Read | `CandidateRepository.pending_chunks()` | Every chunk key not yet done in `pushed_notes`, with its occurrence count, missing note kinds and failed generations ([Data model](../data/data-model.md#pending-chunks)). Chunks with 3 failed generations are left out unless `--retry-skipped` ([0052](../decisions/0052-skip-chunks-after-three-failed-generations.md)). |
| Filter | Filter chain (R14) | `AlreadyInDeckFilter` narrows each chunk's missing note kinds to those Anki does not already have and drops chunks with none left (R11). "Already in the deck" means a note of the tool's note type anywhere in the collection, not only in the deck ([0033](../decisions/0033-count-a-note-as-present-if-the-local-record-or-anki-has-it.md), [0039](../decisions/0039-read-existing-keys-per-note-type-across-the-collection.md)). Known-item filters plug in here later. |
| Rank | Ranker (R13) | `OccurrenceRanker`: partial chunks first, then most occurrences across all processed sources, then the chunk key ([0034](../decisions/0034-rank-partial-chunks-first-then-by-occurrences.md)). |
| Cap | — | Keeps the top N chunks (`--cap`, then environment variable, then 10; R12). N counts chunks, not notes. |
| Pick | Occurrence picker | `ShortestSentencePicker` chooses the sentence and context that feed the cards: the shortest sentence of at least ten words, else the longest; the most recent on ties ([0032](../decisions/0032-feed-cards-from-the-shortest-sentence-of-ten-words.md)). |
| Generate | LLM provider (R17) | One call per chunk returns the citation form, shortened sentence, verbal-style rewrite and meaning ([0012](../decisions/0012-make-both-cards-practise-the-chunk.md), [0049](../decisions/0049-drop-the-translation-card-and-the-hint-language.md)). Responses are cached in SQLite. |
| Build | `NoteBuilder` | The chunk's missing note kinds (only the transformation note since 0049), tagged `learn-german`, `provider::…`, `model::…` and `run::…` (R22). |
| Push | AnkiConnect (R19) | One `add_notes` call per note, so the notes added before a rejection are known ([0047](../decisions/0047-push-notes-one-call-each-and-save-progress-per-chunk.md)). |
| Record | `ChunkStateRepository` | One unit of work per chunk: a `pushed_notes` row per added note with the run ID, and the chunk's error recorded or cleared. |

- Filtering and ranking happen at `sync` time, never at `add` time, because the deck and the occurrence counts change between commands.
- Read to pick is `ChunkSelector.select(cap, retry_skipped=…)` in `application/selection/`. It reads in two short unit-of-work blocks, before and after the filters, so the database is not held while Anki is asked; call it outside any `with uow:` block. Its result pairs each chunk with its picked occurrence and builds the `CardRequest`.
- Generation runs outside any `with uow:` block, because the cache opens its own; the chunk's record block follows the push.
- In `--dry-run` with Anki unreachable, the selector gets an empty filter chain, so deduplication rests on `pushed_notes` alone.
- `--dry-run` runs every stage up to push and prints each note's fields instead of pushing (R23). It writes nothing to Anki, not even the deck or note types, and records no pushed notes or errors, so its failures never count toward skipping. Answers that pass the checks are cached, so a following real `sync` does not pay for them again; failed answers are not cached.
- An `ItemError` (unusable LLM output, a call that failed after retries, a rejected note) is recorded for its chunk and the run continues; the chunk stays pending, and the next sync adds only what is missing, from the cached content (R23a, [0014](../decisions/0014-keep-progress-when-a-run-fails-partway.md)). A `GenerationError` also counts toward skipping: at the third in a row the chunk is skipped by later syncs ([0052](../decisions/0052-skip-chunks-after-three-failed-generations.md)).
- A `FatalError` (Anki gone, the API key rejected, a database failure) stops the run at once. The notes already added for the chunk in hand are recorded, the summary so far is printed and marked as stopped early, and the error goes to stderr.

### Output and exit codes

The run prints a header with the run ID and the tags of every note, one line per chunk as it finishes (`added`, `would add` or `failed`), in a dry run each note's fields, and a summary with the number of chunks and notes and every failed chunk with its error, split into chunks that stay pending and chunks skipped from now on. With no pending chunk it says so and points to `add`. Exit codes: 0 when every chunk worked or nothing was pending, 1 when at least one chunk failed, 2 for a fatal or usage error.

## `reextract`

Reruns the extractors over stored source text after the extractor or the light-verb list changes. Candidates found again keep their status, new ones are added as pending, pending ones no longer found are removed, and ones that already have notes are kept. "Has notes" means the chunk key has a row in `pushed_notes` ([0025](../decisions/0025-track-note-progress-per-chunk-key.md)). The rules live in `application/extraction.py` and are shared with `add --force`.

## `status`

Lists the five most recent sources, the number of pending and partial chunks, and the top pending chunks (`--top`, default 10) from `pending_chunks()`, ordered by the same `OccurrenceRanker` as `sync`, without asking Anki. A chunk Anki already has may show as pending there; `sync` skips it.

## Related

- [Ingest](ingest.md)
- [Generation](generation.md)
- [AnkiConnect](../integrations/ankiconnect.md)
- [Requirements](../product/requirements.md)
- [Note types](../learning-design/note-types.md)
