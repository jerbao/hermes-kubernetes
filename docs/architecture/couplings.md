# Coupling map

Rows checked by `PYTHONPATH=plugins python3 -m sequela check` (part of `make validate`).
Roles: `reads`, `writes`, `generates-disposable`, `cleans`, `defines`, `documents`.
A `generates-disposable` path needs a `cleans` row that covers it; a `cleans` row with
`via <ENV>` counts only while its component reads `<ENV>`.

| resource | kind | component | role | what | notes |
|---|---|---|---|---|---|
| `~/.cache` | path | sequela | writes | any | index under ~/.cache/sequela, rebuilt each session; aedilis sweeps ~/.cache once it lands |
| `~/.hermes` | path | regula | reads | | a stock Hermes home; the store guard refuses writes to its regula/ state folder |
| `AEGIS_SCRATCH_DIRS` | env | aegis | defines | | scratch folders where the write gate lets agents delete |
| `AEGIS_SCRATCH_DIRS` | env | aedilis | reads | | sweeps stale entries in the same scratch folders the aegis gate allows |
