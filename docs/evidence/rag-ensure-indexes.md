# Evidence: durable memory_rag_chunks indexes

Paper only. `RagStore.ensure_indexes()` already defined the watcher indexes
(`created_at`, `metadata.type`, `metadata.symbol`, `metadata.ledger_scope`)
but nothing called it. Construction of the Mongo backend now calls it once
per process, fail-open.

## Before / after

| metric | before | after |
|---|---|---|
| `ensure_indexes` callers | none | `RagStore.__init__` for the Mongo backend |
| indexes created on first Mongo `RagStore()` | `_id` only | `_id` plus the four watcher indexes |
| later `RagStore()` in the same process | no call | skipped after a successful create |
| index create failure | n/a | construct succeeds; next construct retries |

## Tests

`tests/unit/test_rag_store_indexes.py`: once-per-process create, in-memory no-op, fail-open retry, local Mongo index_information.
