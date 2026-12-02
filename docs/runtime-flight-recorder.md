# Mio runtime flight recorder

A Darwin ARM64 native executable can keep a bounded history of managed threads, allocation and garbage collection. The Darwin ARM64 and Linux x64 native CLIs can inspect the resulting V1 file after the process exits. The same five trace commands also accept V2 files with separate critical, allocation, lock and wait histories.

## Record a program

Run these commands from a directory where `sample.mttd` does not yet exist.

```sh
cat > sample.mio <<'MIO'
kaku xs = [20, 22];
chant(xs[0] + xs[1]);
MIO
mio run --record=sample.mttd sample.mio
mio trace inspect sample.mttd
mio trace stats sample.mttd
mio trace check sample.mttd
```

The program prints `42` on stdout. Mio prints the recording path on stderr. For this short run, expect `status=complete`, `history=intact`, `rings=1`, one `PROCESS_START`, one `PROCESS_END` and zero confirmed violations. `mio trace gc` and `mio trace scheduler` list matching events with their stream, sequence, hardware ticks and payload.

| Command | Effect |
| --- | --- |
| `mio run --record program.mio -- arg` | Record to `runtime-<pid>.mttd` in the working directory and pass `arg` to the program. |
| `mio build --record=sample.mttd program.mio -o program` | Embed the path in the instrumented executable. Running the executable creates the trace. A relative path resolves in the executable's working directory. |
| `mio build --record program.mio -o program` | Embed the default path using the **build command's PID**. Subsequent launches need a working directory where that path is available. |
| `mio run --record-memory program.mio` | Exercise the event hooks with anonymous wired memory. The process releases the mapping at exit. |

Choose a fresh path in a directory you control. The recorder uses exclusive creation with mode `0600`. Startup checks disk reservation, mapping and memory locking before entering user code. Initialization or persistence errors can return status 74 and leave a partial file. Keep the file intact while the program runs. After a successful start, the runtime preserves the program's normal output, arguments and exit status when recording completes successfully.

## Read a trace

Inspect and stats report both the completion seal and retained history. A sealed file can have `history=lossy`. Its `dropped` count sums intentional circular overwrites. Check `missing_records` for expected sequences that could not be read and `invalid_records_or_metadata` for validation failures. A process interrupted by a signal or exiting with active workers can leave an unsealed trace with readable events. Inspection returns status 1 for incomplete or corrupt input. Unknown formats are rejected.

`check` distinguishes contradictions in the available evidence (`confirmed`), open transitions at a history boundary (`possible`) and comparisons that lack necessary evidence (`insufficient`). A confirmed violation gives `check` exit status 1. An epoch request may abort before the world stops. A parked mutator can acknowledge a later epoch before resuming. Compare events by local sequence within each ring. Use `tick_hz` to convert elapsed ticks into seconds.

The checker uses the order of events from each producer to validate worker generations and registry requests. A damaged row can hide a later generation or the start of a collection. A retained row at the named start sequence can still disprove a GC context. A worker can acknowledge one epoch and remain parked across later epochs. Its exit from the safepoint refers to the first acknowledged epoch. Two separate park calls can also observe the same epoch during a change of registry owner.

| Evidence | Meaning |
| --- | --- |
| Process and managed-thread lifetimes | Main emits process boundaries. A worker emits create and exit with a generation-tagged ID, plus park and unpark around supported native blocking regions. |
| Collection and safepoints | GC start, mark, sweep and end carry a per-stream cycle context. Registry requests and stopped-world enter/exit carry an epoch. `gc_ticks` sums intervals with both collection boundaries retained. |
| Allocation and reclaim | Events cover registered allocations, terminal allocation failures, out-of-memory handling, large mapping growth and aggregate bytes reclaimed. The fast allocator also records heap lock acquire and release. |
| Wait and wake | Wait entry and wake requests identify a validated control block and word index. A wait can spin or time out. |

## Storage and publication

The file starts with a 128-byte little-endian header followed by either one ring or 129 rings. Stream zero belongs to main. A worker inherits its slot after the predecessor joins and continues its sequence with a new generation-tagged ID. Each ring has a 64-byte header and 512 records of 64 bytes. The two file sizes are 32,960 and 4,235,456 bytes.

| Header offset | Width in bytes | Contents |
| ---: | ---: | --- |
| 0 | 8 | ASCII magic `MIOTTD01` |
| 8, 16, 24, 32 | 8 each | Version 1, expected file size, ring count, records per ring |
| 40, 48 | 8 each | Flags (bit 0 for GC stress, bit 1 for observation) and tick frequency |
| 56, 64, 72, 88 | 8, 8, 16, 24 | Platform, architecture, runtime and build description as zero-padded ASCII |
| 112, 120 | 8 each | Checksum of bytes 0–111 and completion word (zero or ASCII `DONE` padded with zeros) |

The first two ring words hold the committed sequence and current GC cycle sequence. A record contains eight words in order — sequence, ticks, logical thread ID, event number, value, context, detail and checksum. Worker IDs encode `generation × 256 + slot`. Sequences start at 1. Sequence `s` occupies slot `(s − 1) mod 512`. The checksum starts at 2,166,136,261 and processes little-endian 32-bit words using `(checksum × 65599 + word) mod 2³²`. A record covers its first 56 bytes. The format definitions enumerate all event IDs. [V1 format](../bunko/kiso/encoding/mttd/format.mio)

Each producer stores the new slot sequence before replacing its payload. An ARM64 store barrier orders those writes. After writing the checksum, the producer publishes its cursor with a release store. If a producer stops during an overwrite, the reader can report the oldest slot missing while retaining the rest of the committed window. The event hook reads the hardware counter and writes to the preallocated mapping. Persisted mode has a separate pthread outside the mutator registry for periodic asynchronous sync. When shutdown finds zero pending producers, it claims the idle writer state. If a periodic sync is in progress, shutdown polls for its result at one-millisecond intervals for up to one second. A helper error or timeout exits with status 74 and leaves the trace unsealed. Once shutdown owns the writer state, it syncs the mapping, publishes the completion word and syncs the header. A failed header sync clears that word and attempts to sync the cleared header before reporting the error. With active producers, shutdown leaves the file unsealed and reports any helper failure it has observed. Durability after a machine or storage failure depends on which writes reached the device. [Darwin recorder](../bunko/kiso/aot/lower/flight_recorder.mio)

V1 supports local sequence numbers through `2^52 − 1`. An attempted event beyond this limit leaves the final window and GC cycle counter intact. At normal shutdown the program reports `E_TRACE_SEQUENCE_LIMIT` on stderr, exits with status 74 and leaves the file unsealed. A reported synchronization failure uses `E_TRACE_SYNC`. Initialization errors use `E_TRACE`.

For V2 files, the summary gives the byte budget, per-class capacities and loss counts. GC and scheduler listings include both the class sequence and producer sequence. [V2 format and CLI output](trace-tail-v2.md)

## Supported profiles and limits

The recording backend currently supports pure Mio Darwin ARM64 executables, including GC stress and observation. The Linux x64 compiler can cross-build a Darwin ARM64 image and inspect traces offline. External C ABI, shared libraries and concurrent Old GC diagnostic worker profiles are outside this recorder profile. Ordinary builds omit the recorder.

The records describe OS threads and the existing GC safepoint protocol. Object addresses can be reused. V1 has no stable object IDs, general atomic outcome stream, or complete record of individual frees. Cross-stream timestamps alone cannot establish causality. A bounded tail supports post-mortem inspection. Deterministic replay and reverse execution require more information.

## Reproduce the native checks

```sh
mio test bunko/kiso/encoding/mttd
python3 tests/runtime-flight-recorder/verify.py --mio /path/to/candidate/mio
python3 benchmarks/flight-recorder/run.py --mio /path/to/candidate/mio \
  --baseline-mio /path/to/unmodified/mio --output recorder-benchmark.json
```

The integration test and benchmark run on Darwin ARM64. The benchmark compares ordinary builds from the baseline and candidate with anonymous and persistent recording. The single-thread case executes two million allocation iterations. The second case distributes eight million iterations among four workers. The report includes executable digests, per-run process measurements, retained records and overwrites. Separate observation runs measure GC work.
