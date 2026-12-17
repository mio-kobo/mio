# Mio bounded trace header, version 2

The `kiso/encoding/mttd` package encodes and decodes the 320-byte `MIOTTD02` header. A producer owns four circular event buffers. Separate capacities let a program retain critical events when allocation or lock traffic is high. The native recording commands currently produce [V1 files](runtime-flight-recorder.md).

## Inspect a V2 file

Run the ordinary trace commands on a V2 file with either native reader.

```sh
mio trace inspect sample.mttd
mio trace stats sample.mttd
mio trace gc sample.mttd
mio trace scheduler sample.mttd
mio trace check sample.mttd
```

Each summary reports `format_version=2`, the mapped file and configured budget in bytes, and the producer stride. The `class.critical.*`, `class.alloc.*`, `class.lock.*` and `class.wait.*` fields give each class's capacity per producer and its observed history across slots. A first or last tick of −1 indicates an empty class. The total `events` counts merged, unambiguous rows. A duplicate producer ordinal can leave individually valid rows in two class counts.

GC and scheduler listings are grouped by physical slot and ordered by producer sequence within the slot. Each row includes `class_seq`, `producer_seq`, hardware ticks, actor, payload and site ID. A confirmed transition in check output also includes the numeric event kind. Clock values from different slots do not establish execution order.

A sealed stream with valid metadata can report `history=lossy` and exit successfully when it has overwritten or filtered events. An incomplete or corrupt file returns status 1. A confirmed protocol violation also makes `check` return 1. The other commands report the data available for inspection. Invalid command usage returns 2.

## Header layout

Integers occupy eight bytes in little-endian order. Integer values with bit 63 set are invalid. Fixed-width text contains nonempty printable ASCII followed by zero padding up to the field width. A full-width string needs no terminator.

| Byte offset | Contents |
| ---: | --- |
| 0 | Eight literal bytes `MIOTTD02` |
| 8, 16, 24, 32 | Schema 2, exact total file length, producer count (1 or 129), header size 320 |
| 40, 48 | Observation flags (bit 0 for GC stress, bit 1 for observation), positive clock frequency in Hz |
| 56, 64 | Recording platform `darwin` and architecture `arm64`, eight bytes each |
| 72, 88 | Runtime identifier (16 bytes) and build description (24 bytes) |
| 112, 120 | Header checksum, then a seal of zero or the four bytes `DONE` followed by four zero bytes |
| 128, 136 | Required capability mask (zero in this schema), configured byte budget |
| 144, 152, 160, 168 | Row size 80, producer header size 64, class header size 64, class count 4 |
| 176, 184 | Exact producer stride, then a reserved zero word |
| 192, 224, 256, 288 | Class descriptors in order of class ID |

Each descriptor contains four words in order. They give the class ID, its capacity in rows, the row size in bytes and the offset of its class header from the start of the producer. The IDs are 1 for critical, 2 for allocation, 3 for locks and 4 for waits. Each capacity must be a positive power of two. Unknown schema versions, flag bits and required capabilities cause an error.

The checksum covers all 320 bytes with bytes 112–127 treated as zeros. Start with 2,166,136,261. For each little-endian 32-bit word, compute `(state × 65599 + word) mod 2³²`. The stored checksum occupies an eight-byte field with its upper half zero. Updating the completion seal preserves the checksum.

## Geometry and budget

The file starts with the header, followed by consecutive, equal-sized producer regions in physical slot order. Each begins with a 64-byte producer header. Each class then contributes its 64-byte header followed by `capacity × 80` bytes of records. The four descriptors must specify exactly the offsets derived from those capacities. The producer stride must equal the end of the fourth class. The total must equal `320 + producers × stride`.

| Capacities in descriptor order | Producers | Class header offsets | Producer stride | Total bytes |
| --- | ---: | --- | ---: | ---: |
| 1, 1, 1, 1 | 1 | 64, 208, 352, 496 | 640 | 960 |
| 128, 128, 64, 64 | 1 | 64, 10368, 20672, 25856 | 31040 | 31360 |
| 128, 128, 64, 64 | 129 | 64, 10368, 20672, 25856 | 31040 | 4004480 |

The default budget is 16 MiB and the maximum is 64 MiB. The declared budget must cover the entire file, including all metadata and every worker slot. Independently validate the dimensions against that limit before using them to compute byte ranges or allocate storage.

`encode_v2_header` returns a fresh byte array. Out-of-range values, including text that would need truncation, produce an error and an empty array. `decode_v2_header(data, available)` reads only the header from the supplied prefix. A successful result owns its class capacities and offsets. A caller reading a whole file must additionally verify that its actual size equals the decoded total. The four-byte completion seal alone supplies no evidence about a class's retained events.

The golden vectors are constructed independently with Python's little-endian binary packing. Run the encoder and decoder against them with `python3 tests/runtime-flight-recorder/geometry/verify.py --mio /path/to/mio`.

## Reading a file and its class windows

On Darwin ARM64 and Linux x64, `selfhost/trace.read_tail(path)` identifies V1 and V2 files from their magic. A successful V2 read returns the complete byte image and its validated header. A short V2 file reports incomplete, even when its seal says `DONE`. An extra byte reports corrupt. V1 keeps its earlier partial-file recovery.

Stream zero belongs to the main thread. A physical worker slot can serve several joined generations. The first three words of each producer header contain the highest issued producer sequence, current generation and most recent GC start's producer sequence. The first four words of each class header contain its committed head, overwritten count, filtered count and last committed producer sequence. Remaining header words are reserved and must be zero.

| Class | Events |
| --- | --- |
| 1, critical | Process boundaries, GC phases, safepoints, epoch transitions, worker creation, exit, park and unpark, allocation failure, reclaim, expansion and out of memory |
| 2, allocation | ALLOC |
| 3, lock | LOCK_ACQUIRE, LOCK_RELEASE |
| 4, wait | WAIT, WAKE |

A row holds ten words in order — class sequence, ticks, logical actor, event kind, value, context, detail, producer sequence, site ID and checksum. Site ID zero means unavailable. The checksum covers the first 72 bytes with the same recurrence as the header. Each class starts at sequence 1. A producer assigns one sequence per issued event across its four classes, including filtered events. Joining and reusing a worker slot preserves both sequences. Heads and issue counters range from zero through `2^52 − 1`.

`read_class(input, slot, class_id)` returns the validated rows of one class in increasing class sequence. Its window starts at `max(1, head − capacity + 1)`. Only the committed head makes rows visible. A full-sized unsealed file can contain an interrupted overwrite of the oldest row. If that slot now names the next legal sequence, the reader marks one row missing and continues with the rest of the committed window. An unpublished row beyond the head contributes no event, even with a valid checksum.

A class window counts invalid rows and metadata contradictions separately. In an unsealed file the issued and loss counters may reflect different stages of publication. A sealed class must account for its overwrites, respect the producer's issue and generation bounds, and have zeroes in unused slots. Bounds, event classes and the physical placement of each record are validated before the returned rows can serve as evidence. Comparing events from different classes uses producer sequences within the same physical slot.

## Combining a producer's classes

`read_producer(input, slot)` returns four class windows and one stream of events ordered by producer sequence. Each event retains its original class sequence and site ID. Two physical worker slots can use the same ordinal. Within one slot an ordinal can name only one event. If multiple classes claim it, the reader lists the ordinal once in `duplicate_sequences` and excludes all its claimants from the merged stream. Their class windows remain available for inspection. If the tick value decreases between successive unambiguous events, the later ordinal appears in `clock_regressions`. The reader preserves producer order.

In a sealed producer the sum of the four class heads plus their filtered counts must equal the issued count. Overwrites are already included in each class head. The reader subtracts verified counts from the available total to bound the calculation. An invalid counter marks the affected class. A known subtotal larger than the entire producer count is already a contradiction.

The first retained row of each class also sets a deadline for that class's overwritten rows. For example, if two classes each lost a row and their first retained rows both precede ordinal 5, there must be at least two unused ordinals before their respective first rows. A spare ordinal after both rows cannot explain an earlier overwrite. The reader checks this placement when class rows and counters are intact. Filters can occupy the remaining holes. The file does not identify which class caused each individual hole.

An unsealed snapshot can capture independently published counters at different steps. Its class heads still define the committed windows. The merge reports duplicate ordinals and clock observations on the retained data while leaving the sealed accounting checks for complete snapshots.

## Checking retained protocols

`check_v2(input)` checks the process boundaries, worker lifetimes, epoch and safepoint transitions, collection phases and allocator lock protocol. GC context values refer to producer ordinals. The whole-file report separates confirmed contradictions, open or uncertain transitions, lost records and invalid bytes or metadata. Each class also reports its per-producer capacity, retained rows, overwrites, filters, missing or invalid rows, affected metadata slots, and first and last observed ticks. A class with no observed event reports −1 for both ticks.

A gap in allocation history can coexist with a fully observed collection. If the sealed critical class accounts for the entire interval, its phase transitions and both timestamps still establish the collection duration. Loss of a lock transition makes the lock state unknown. Loss in the critical class can also hide collection, epoch and lifetime transitions. The checker uses the oldest retained class ordinal and the class's filter and integrity evidence to decide which facts survive. Duplicate ordinals and unsettled publication limit what a missing event can prove.

The sealed GC-cycle hint must be compatible with the retained rows. It may name an older, overwritten start. A retained row at that ordinal can disprove the hint, as can a later observed GC start. The hint in an unsealed file is advisory. A clock regression within a producer or an overflow while summing durations makes the GC tick total unavailable (−1).

## Recording a V2 image on Darwin ARM64

Use `compile_class_recorded` in `kiso/aot/lower` with the four class capacities and a byte budget. Pass the imports and private word count from `class_recording_layout` to the native linker. Programs with managed worker bindings reserve 129 producer regions at startup. A single-producer program reserves one. An empty output path records in memory. A file path starts the asynchronous writer and creates an exclusive mode-0600 file. The compiled program reads the counter frequency at startup.

Lowering checks the complete writable recorder reservation before emitting a runnable image. Charge the file geometry rounded up to 16 KiB, the private words and worker bindings rounded up to 16 KiB, and 128 bytes per possible concurrent event hook. Persisted mode adds 128 KiB for the writer. It requests a 64 KiB pthread stack and accounts for its guard, pthread data and page rounding. With one producer and capacities of one, the minimum budgets are 32,896 bytes in memory and 163,968 bytes persisted.

Each producer publishes to its event's class, writing the sequence before reusing a slot and releasing the class head after the checksum. A full allocation class can overwrite its own allocations while critical GC, epoch and thread events retain their own window. When the critical class fills, its overwrite counter advances. An exhausted producer or class sequence prevents further publication at that limit and makes shutdown report a recorder error with the trace unsealed.

Run the signed producer and independent byte verifier on Darwin ARM64 with `python3 tests/runtime-flight-recorder/priority/verify.py --mio /path/to/mio`.
