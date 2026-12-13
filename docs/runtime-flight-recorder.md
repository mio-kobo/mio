# Mio Runtime Flight Recorder V0.1

The flight recorder keeps a bounded execution history for Darwin ARM64 native executables. It captures GC, allocator and pthread mutator events in the running program. The [format constants](../bunko/kiso/encoding/mttd/format.mio) define the file layout and event numbers. The [Darwin emitter](../bunko/kiso/aot/lower/flight_recorder.mio) and [CLI reader](../selfhost/cli/trace.mio) use that contract.

## Record and inspect a program

```sh
mio run --record program.mio
mio run --record=runtime.mttd program.mio
mio trace inspect runtime.mttd
mio trace stats runtime.mttd
mio trace gc runtime.mttd
mio trace scheduler runtime.mttd
mio trace check runtime.mttd
```

With bare `--record`, the CLI prints `runtime-<pid>.mttd` on stderr. The program retains its stdout, arguments and exit status after recorder startup. Choose a new path on a local filesystem. The runtime creates the file exclusively with mode `0600` and resolves relative paths from the executable's working directory.

`mio build --record=runtime.mttd program.mio -o program` produces an instrumented executable for repeated experiments with a fresh output file at each launch. `--record-memory` exercises the same event hooks and uses an anonymous mapping for benchmarking. Ordinary builds and runs omit the recorder's code and storage. `--gc-stress` and `--observe` can be combined with recording on Darwin ARM64.

Inspect the file after the executable exits. `status=complete` means the recorder sealed a normal exit after all producers stopped. Check `history` for `intact`, `lossy` or `partial`. `dropped` reports intentional overwrites in retained streams. `missing_records` and `invalid_records_or_metadata` report gaps or damage. An interrupted file may still contain valid events. The CLI prints those events and returns status 1 for incomplete or corrupt input. `check` also returns 1 for a confirmed invariant violation.

`gc` and `scheduler` print events by stream and local sequence. Compare `ticks` using the header's `tick_hz` to place events on the host clock. Event order across streams is observational. Use the registry epoch number to associate a safepoint with its request, and use `(stream, context)` to associate collector phases with their GC cycle. `gc_ticks` sums start-to-end intervals with both boundaries retained.

## Producer ownership and persistence

```mermaid
flowchart LR
    M[Main mutator] --> R0[Main ring]
    W[Managed pthread] --> RN[Ring for its runtime slot]
    R0 --> F[Shared file mapping]
    RN --> F
    P[Recorder pthread] -->|Periodic MS_ASYNC| F
    E[Normal process exit] -->|MS_SYNC and completion marker| F
    F --> C[mio trace]
```

A trace has one ring in a plain executable and 129 in a threaded executable. Each ring holds 512 records. The runtime reserves and wires the mapping before the managed program starts. Each producer writes to its own ring. A later pthread can inherit a ring only after the existing join protocol releases its context slot. The successor continues the ring sequence and records its own generation-tagged thread ID.

A hook reads the architectural monotonic counter, fills a 64-byte record, computes a 32-bit checksum and commits the ring's high-water sequence with a release store. The hook takes no lock, allocates no Mio objects, makes no syscall and performs no global atomic increment. The only shared recorder counter tracks pending and live producers at pthread creation and exit. The GC and allocator use their original roots, locks and epoch state transitions.

In persisted mode a separate pthread calls `msync(MS_ASYNC)` about once per second. It operates on the mapping outside Mio's mutator registry. The recorder syncs all pages at normal exits with zero pending producers, then writes and syncs the completion marker. Normal exit with active workers follows Mio's existing shutdown semantics and leaves an incomplete trace. An asynchronous flush failure ends the writer's periodic flush loop. The normal exit path still attempts its synchronous flush.

## Events and invariant checks

| Events | Recorded transition or value |
| --- | --- |
| `PROCESS_START`, `PROCESS_END` | Main entered the recorded image or reached the normal exit path. |
| `GC_START`, `GC_END`, `GC_MARK_START/END`, `GC_SWEEP_START/END` | Minor or major collection and its phases. `GC_START` value 1 denotes minor and 2 denotes major. The cycle context is the local sequence of `GC_START`. |
| `SAFEPOINT_REQUEST`, `SAFEPOINT_ENTER/EXIT` | Registry publication of a request and the actual park/resume pair. Its context is the first epoch acknowledged by the parked mutator. The protocol can acknowledge a newer epoch before that park returns. |
| `EPOCH_ENTER/EXIT` | The GC coordinator reached or released the stopped world. Context is the registry epoch. |
| `ALLOC`, `ALLOC_FAILURE` | A registered managed allocation or a final failed request. Value is the requested payload bytes. Detail is the packed allocator kind. Failed fast-path attempts can still take the ordinary allocator path. |
| `OUT_OF_MEMORY` | The runtime reached its terminal allocation error path. This also covers requests rejected before the allocator is entered. |
| `ALLOCATOR_EXPAND`, `ALLOCATOR_RECLAIM` | Successful large-object mapping size or aggregate managed bytes reclaimed by a collection. |
| `THREAD_CREATE/EXIT`, `THREAD_PARK/UNPARK` | Entry and retirement of a managed pthread and transitions into and out of GC-safe native blocking regions. Main uses the process events. |
| `WAIT`, `WAKE` | Word wait entry or wake request against a validated `kiso/thread` control block. Value and context are the block handle and word index. Wait may return during spin or after a timeout. |
| `LOCK_ACQUIRE/RELEASE` | The allocator fast path acquired the heap lock or reached its release. |

`trace check` reports `confirmed` for contradictions in available evidence, `possible` for open lifetimes or transitions at a partial history boundary, and `insufficient` when evidence required for a comparison is missing. It checks collector phases, collection entry under a stopped epoch, safepoint requests and pairs, stopped epochs, the allocation lock, blocking regions and worker lifetimes. An epoch request can abort before the world stops.

## Binary format version 1

The file is little-endian. Every numeric field occupies eight bytes. Values read by Mio fit a nonnegative signed word. A complete file is either 32,960 bytes or 4,235,456 bytes.

| Header offset | Bytes | Field |
| ---: | ---: | --- |
| 0 | 8 | ASCII magic `MIOTTD01` |
| 8 | 8 | Format version, currently 1 |
| 16 | 8 | Expected file length |
| 24 | 8 | Ring count, 1 or 129 |
| 32 | 8 | 512 records per ring |
| 40 | 8 | Configuration flags, bit 0 for GC stress and bit 1 for GC observation |
| 48 | 8 | Counter frequency in Hz |
| 56 | 8 | OS, zero-padded ASCII `darwin` |
| 64 | 8 | Architecture, zero-padded ASCII `arm64` |
| 72 | 16 | Zero-padded Mio runtime version |
| 88 | 24 | Zero-padded build description |
| 112 | 8 | Checksum of bytes 0 through 111, zero-extended |
| 120 | 8 | Zero for an unsealed trace or ASCII `DONE` followed by four zero bytes |

The rings follow the 128-byte header. Each ring starts with a 64-byte header whose first word is the last committed sequence. The second word is the producer's current GC cycle sequence. The rest is reserved. Each ring's 512 records contain, in order, sequence, ticks, generation-tagged logical thread ID, event number, value, context, detail and checksum. A pthread ID is `generation × 256 + slot` for slots 1 through 128. Main uses ID 0.

Sequence numbers start at 1. For a committed sequence `n`, the reader expects the window `max(1, n − 511)` through `n` at slots `(sequence − 1) mod 512`. The overwrite count is `max(0, n − 512)`. An interruption can leave a slot partly written or leave the next record ahead of the committed cursor. The reader validates each expected slot and rejects unexpected trailing data and unknown versions before interpreting the payload.

The noncryptographic checksum starts at 2,166,136,261. For each little-endian 32-bit word, multiply the running value by 65,599, add the word, then keep the low 32 bits. The record checksum covers its first 56 bytes. V1 uses fixed-width records and headers.

## Scope and recovery

Recording currently targets the published Darwin ARM64 pure Mio AOT paths. Linux and Windows have separate emitters and GC or thread implementations. Recorded builds with external C ABI declarations, shared libraries and compiler-internal concurrent Old GC profiles are outside V0.1.

The recorder reserves a fixed amount of disk space and wired memory at startup. Unsupported storage, an existing file, or a failed reservation returns status 74 before user code. An output created before a startup failure may be incomplete. Keep the file in a directory you control, and avoid truncating or modifying the file while it is mapped. The periodic flush is best effort. A process kill may leave inspectable events, while a system crash or storage failure can lose additional data.

The runtime currently offers OS threads. The N:M scheduler, coroutine migration and work stealing do not have production event sources. Allocator addresses can be reused and V1 omits object identity. Individual ordinary-heap frees, retirement and reclamation epochs, arbitrary atomics and lock operations outside the allocator fast path have no V1 events. The observed heap epoch is the existing stopped-world protocol. Causal links beyond registry epochs and local event pairs require more runtime instrumentation.

V0.1 provides execution history for post-mortem investigation. Deterministic replay, restoring snapshots and executing backwards are future versions. The current events cannot reconstruct every real multicore race.

| Planned version | Work |
| --- | --- |
| V0.2 | Schedule fuzzer and stable scheduling decision IDs |
| V0.3 | Deterministic replay with nondeterministic inputs, atomic outcomes and explicit causal links |
| V0.4 | Runtime checkpoints and stable state identities |
| V0.5 | Reverse debugging over checkpoints and replay |
| V0.6 | Parallel replay with validated cross-worker ordering |

## Reproduce validation and performance

```sh
mio test bunko/kiso/encoding/mttd
python3 tests/runtime-flight-recorder/verify.py --mio /path/to/mio
python3 benchmarks/flight-recorder/run.py --mio /path/to/mio \
  --baseline-mio /path/to/unmodified/mio --output recorder-benchmark.json
```

The benchmark compares the unmodified compiler's output with three candidate modes. It compares executable hashes for the two disabled images, rotates execution order and scopes `wait4` measurements to the program process. The multi-worker case reuses `alloc_scale(4)` from [the thread benchmark](../benchmarks/threads/efficiency.mio). Separate `--observe` runs measure completed GC cycles for each mode. CPU deltas include runtime interaction and persistence work, so they are estimates of incremental cost.

### Local measurements

Apple M4 Pro, macOS 15.8.2. Five repeats per mode, with 2 million iterations on one thread and 8 million across four workers. Wall time, process CPU and peak RSS are medians. GC time is the sum of minor and major collector timers from one separate observed run per mode. Active heap size and collection counts varied between runs, including the two byte-identical disabled images.

| Workload | Mode | Wall | Process CPU | Peak RSS | GC time |
| --- | --- | ---: | ---: | ---: | ---: |
| Single thread | Baseline | 193 ms | 182 ms | 234.8 MiB | 19.34 ms |
| Single thread | Disabled | 189 ms | 181 ms | 230.8 MiB | 16.13 ms |
| Single thread | Memory | 212 ms | 200 ms | 190.5 MiB | 27.84 ms |
| Single thread | Persisted | 204 ms | 196 ms | 190.7 MiB | 68.54 ms |
| Four workers | Baseline | 2.402 s | 8.702 s | 65.9 MiB | 46.26 ms |
| Four workers | Disabled | 2.409 s | 8.461 s | 65.9 MiB | 50.22 ms |
| Four workers | Memory | 2.567 s | 9.659 s | 58.4 MiB | 46.90 ms |
| Four workers | Persisted | 2.790 s | 10.323 s | 57.1 MiB | 45.69 ms |

| Persisted workload | Produced events/s | Retained | Overwritten | File |
| --- | ---: | ---: | ---: | ---: |
| Single thread | 19.61 million | 512 | 3,999,651 | 32,960 B |
| Four workers | 19.67 million | 2,478 | 54,864,018 | 4,235,456 B |

Both allocation workloads turn the rings over many times. Throughput counts both retained and overwritten events. The retained window in these runs did not capture complete GC intervals, so the separate collector telemetry supplies the GC timings. The benchmark does not isolate the recorder thread's CPU from mutator CPU.
