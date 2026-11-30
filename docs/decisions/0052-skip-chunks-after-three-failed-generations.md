---
title: Skip a chunk after three failed generations in a row
summary: chunk_errors counts unusable answers per chunk; at three, sync leaves the chunk out and status reports it, until sync --retry-skipped or a success.
status: active
updated: 2026-11-30
---

# Skip a chunk after three failed generations in a row

## Context

[0014](0014-keep-progress-when-a-run-fails-partway.md) keeps a failed chunk pending, and the next sync tries it again. That suits a passing failure: a timeout, a rate limit, a note Anki rejected. It does not suit a chunk that is wrong itself. The extractor finds some false positives ([NVV extraction](../system-design/nvv-extraction.md#known-limitations)), for example `abschluss|geben` from *Es werde keinen Abschluss mehr geben*, an *es gibt* the matcher missed. For such a chunk the LLM correctly writes no NVV, the sanity checks reject its answer ([0036](0036-check-card-content-then-cache-it-in-its-own-transaction.md)), and a rejected answer is not cached. The chunk then costs one LLM call in every sync, forever, and takes a place under the cap that a good chunk could have had. With a large cap, such as 100 chunks, several of these add up.

## Decision

- **Count failed generations.** `chunk_errors` gets the column `failed_generations` (migration `0003`). A `GenerationError`, meaning the answer was refused, cut off, invalid or failed its checks, adds one. Other item errors leave the count as it is: a request that failed after retries, or a note Anki rejected. A success deletes the record, so the count measures failures in a row.
- **Skip at three.** A chunk with `SKIP_AFTER_FAILED_GENERATIONS` (3) failed generations is skipped. `ChunkSelector` leaves it out before the filters, so it takes no place under the cap and Anki is not asked about it. `status` counts skipped chunks apart from the pending ones and leaves them out of its list.
- **Say so.** The run summary lists a chunk that has just reached the limit under "Skipped from now on", apart from the chunks that stay pending. `status` prints how many chunks are skipped and how to retry them.
- **Retry on request.** `sync --retry-skipped` includes skipped chunks again, for example after a prompt, model or extractor change. A success clears the record. Another failure keeps the chunk skipped.
- **Dry runs do not count.** They record no chunk state ([0046](0046-check-settings-and-anki-before-selecting-and-keep-dry-runs-read-only.md)), so they cannot skip a chunk.

## Alternatives considered

- **Skip after the first failed check:** some checks fail on good chunks now and then, for example the word count of the shortened sentence. One unlucky answer would lose a good chunk.
- **Cache failed answers:** the next sync would get the same bad answer for free, and a passing failure could never recover.
- **Count every item error:** a rate limit or an Anki outage during a large run would skip good chunks.
- **A setting for the limit:** nobody needs to tune it yet, and a constant keeps settings, docs and tests smaller. It can become a setting later without a migration.
- **Delete skipped chunks' candidates:** `reextract` would bring them back, and the evidence of an extractor false positive would be lost.

## Consequences

- A chunk the LLM cannot turn into a card costs at most three calls, then none.
- Under a large cap, each failure in the run summary is either "stays pending" or "skipped from now on". Skipped chunks show in `status`.
- Errors recorded before migration `0003` start at zero failed generations.
- `--retry-skipped` is the only way back short of a success. After an extractor fix, `reextract` removes the false positives' candidates instead ([0017](0017-split-the-cli-into-add-and-sync.md)).

## Related

- [Data model](../data/data-model.md)
- [Pipeline](../system-design/pipeline.md)
- [0014 Keep progress when a run fails partway](0014-keep-progress-when-a-run-fails-partway.md)
