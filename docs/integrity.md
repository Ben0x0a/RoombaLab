# Integrity of the raw log

What RoombaLab records to make changes visible, what the verification checks, and what it cannot prove.

```mermaid
flowchart LR
  M[Message] --> R[Row: payload, time, transport<br/>+ SHA-256 + chain value]
  R --> D[(Database)]
  D -->|each copy or clean-up| A[Anchor file:<br/>last seq + chain value]
  D -->|clean-up| Z[Archive + SHA-256]
  Z -.->|recorded in the log| D
  A -->|backup| E[Copy on another machine]
```

## The chain

Each row of `raw_messages` stores `raw_sha256`, the SHA-256 of its payload, and `chain_sha256`, which also depends on the
row before. The formula is given by `chain_version`:

| Version | Written by | `chain_sha256` is the SHA-256 of |
|---|---|---|
| 1 | 0.1, 0.2 | `previous\|seq\|source\|operation\|payload` |
| 2 | since 0.3 | the compact JSON array `[2, previous, seq, received_at, source, operation, transport, payload]` (UTF-8, no spaces, characters not escaped; `previous` is `null` for the first row) |

Version 1 did not cover the time and the transport: for those rows, a changed time is not detectable. The first start of
0.3 on an older database adds a `chain:upgrade` row, which marks where the full protection begins.

## Anchors

A chain alone shows only that the rows present fit together. Somebody who can write to the database can delete the last
rows, or change a row and recompute every hash after it. So each database copy and each clean-up adds a line with the
last `seq` and its chain value to `data/roombalab-chain-anchors.jsonl`. Verification compares the log with every line.

The file only grows. **Its value comes from a copy kept on another machine**: the older copy must be the exact beginning
of the current file. To check it, with the older copy in `old.jsonl`:

```bash
cmp <(head -c "$(wc -c < old.jsonl)" data/roombalab-chain-anchors.jsonl) old.jsonl && echo "same beginning"
```

If the last rows disappear, for instance after restoring an older database, new messages are numbered after the highest
anchored `seq`. No number is used twice, and the gap stays visible.

## Clean-ups

A clean-up archives rows, reads the archive back, then deletes the rows and adds a `retention:prune` row in a single
transaction. That row holds:

- `deleted_seq_ranges`: exactly which rows were deleted;
- `range_previous_chain_sha256`: the chain value before each range, so that a row left alone between two deletions cannot be
  rewritten;
- `archive_file` and `archive_sha256`.

## Verifying

**Raw data → Verify integrity** in the page, or `GET /api/verify`. *Verify archives too* (`?archives=true`) also reads
every archive file. On the command line, with an exit code of 1 on a break:

```bash
docker compose exec roombalab /app/.venv/bin/python -m roombalab.integrity --archives
```

| Field | Meaning |
|---|---|
| `ok`, `break_at_seq`, `reason`, `breaks` | result, first problem, and up to 50 problems |
| `checked` | rows verified before the first problem |
| `recorded_gaps` | gaps explained by clean-ups |
| `unchecked_edges` | rows next to clean-ups made before 0.3; reading the archives checks them |
| `anchors.matched` / `deleted_rows` | anchors that agree with the log / whose row is now in an archive |
| `last_seq`, `last_chain_sha256` | the head of the chain: note it before moving the data, compare it after |

## Limits

- Rows added since the last anchor can be changed by whoever controls the database. `SNAPSHOT_HOURS` sets that delay.
- Whoever controls the database **and** every copy of the anchor file can rewrite everything.
- The chain proves that the log did not change, not that the robot sent it: RoombaLab does not check the robot's
  certificate.
- It is not a complete chain of custody on its own.
