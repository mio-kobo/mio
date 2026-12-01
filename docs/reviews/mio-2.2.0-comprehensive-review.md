# Mio 2.2.0 engineering review

This review started from `mio-kobo/mio:Mio-2.2.0` at `4e3b9f15a5d72b0622fa9fc44b2ec627c1e0b87c`. The local checkout and upstream tip agreed. The production changes are at `3ed9acfc265daa71b0846fb7fd3ef3935866480f`, with final regression harness refinements at `b47896ac6d37a9883e25c745730ec51ace52f649`.

The target is self-hosting and the baseline reaches an exact Darwin ARM64 Full fixed point. A focused repair series addresses independently observed compiler, runtime, Bunko and evidence-gating defects. Distribution readiness still depends on the six-platform candidate checks, stable release evidence and review of shared Linux descriptor lifetimes.

## Scope and verification method

| Area | Source surfaces and evidence |
| --- | --- |
| Frontend | Go and Mio lexer, parser, AST, resolver, imports, type checking, nullable flow and diagnostics. Differential programs cover publication, return analysis and misplaced control flow. Native and Go formatter checks cover mixed line endings. LSP and playground exercise the shared frontends through their protocol and Go suites. |
| Ownership and threads | Canonical Channel/send/start checks, alias summaries, global escapes, worker closure effects, failed-send forwarding and the handoff contract from #155. Darwin and Linux thread drivers cover join, reclamation, bounded allocation, concurrent close, invalid publication and GC stress. |
| GC and blocking I/O | Darwin native roots, allocation, collector telemetry and Linux blocking transitions. Runtime ABI runs in normal and stress modes. Linux exercises filesystem pipes, stdin poll, process wait, TCP and Reactor. The process regression observes a real signal and child exit status. |
| ABI and backends | Reviewed the ARM64 common resource I/O path, Linux AMD64 runtime emitters and selected platform adapters. Native ABI tests and FFI fixtures exercise supported signatures and binary formats. Checked the six-platform workflow and target dispatch. |
| Bunko and FFI | Reviewed array/string/bytes, encoding, JSON, path, filesystem, networking, thread, FFI buffer/view lifetime and public contracts. Selected Bunko native suites and the public-function inventory provide executable coverage. C fixtures provide independent ABI output checks. |
| Bootstrap and releases | Reviewed the Native V21 pin, GitHub release asset identity, A/B/C/D, Full/Core generation, native report selection, source provenance, package and installer checks, distribution isolation and Sigstore inputs. Local stable-input replay uses the production sandbox. |

Priorities use P0 for memory corruption, races, deadlocks, invalid executables or fundamental correctness, P1 for important runtime, compiler or release correctness, and P2 for functional and reporting defects. VERIFIED entries have a corresponding candidate check. Source observations that still need a complete lifetime review are tracked below.

## Confirmed defects and repairs

| Priority | Status | Location and cause | Reproduction and verification |
| --- | --- | --- | --- |
| P1 | VERIFIED | [Linux AMD64 spawn lowering](../../bunko/kiso/aot/lowerlinux/runtime_os.mio). The parent returned a Linux `wait4` interruption to the caller and left the child unwaited. The reachable spawn wrapper now emits a same-PID retry loop inside the existing GC blocking region. | [C signal fixture and Mio case](../../tests/ffi/linux-amd64/cases/spawn-interrupt.mio). Baseline returned `-4`. The candidate reaped a child with exit `23` after 20 observed interrupted waits. Threaded blocking-I/O witnesses passed in both modes. Three representative images outside the reachable spawn path remained byte-identical. |
| P1 | VERIFIED | [Mio statement checking and flow](../../selfhost/typecheck/statement.mio). Explicit two-branch guards lost a surviving non-null fact. A value expression of type `unit` could pass the checker as a return statement and fail later during lowering. Branch merging now preserves a surviving binding when its version is unchanged, and unit functions require a bare return. | [Differential programs](../../selfhost/typecheck/typecheck_diff_test.go) cover both guard orientations, reassignment, a unit-valued call and bare return. Native execution of the valid guards printed `42, 42, 0, 0`. [Mio-native tests](../../selfhost/typecheck/typecheck_test.mio) exercise both repairs. |
| P1 | VERIFIED | [Mio resolver](../../selfhost/resolver/resolver.mio) and [frontend diagnostics](../../selfhost/frontend/compiler.mio). Root-level return selected an unrelated message and the checker added duplicate loop-control diagnostics. The resolver now emits the matching diagnostic and applies each function's own loop depth. | [Resolver differential](../../selfhost/resolver/resolver_diff_test.go) and [native frontend test](../../selfhost/frontend/analysis_test.mio) cover root level and a closure nested in an outer loop. A valid loop control in its own function remains accepted. |
| P1 | VERIFIED | [Go worker call checking](../../internal/typecheck/ownership_thread.go). Worker calls used unresolved local alias symbols while the Mio checker followed stable aliases to known functions. Both now resolve stable aliases before checking the same effect rules. | [Shared publication corpus](../../tests/threads/testdata/publication.json). Baseline Go rejected the worker-local helper chain and fresh-entry factory alias. Mio accepted both. The revised Go and Mio diagnostic checks agree. |
| P1 | VERIFIED | [Linux FFI Buffer slots](../../bunko/kiso/ffi/linux/memory.mio). Releasing a root invalidated its views but left their bounded table slots occupied until explicit view release. Root release now retires its dependent views and preserves view generation checks. | [Owned and borrowed root tests](../../bunko/kiso/ffi/linux/memory_test.mio) fail on baseline and pass on candidate. Both verify stale view isolation and slot reuse. |
| P1 | VERIFIED | [Native summary](../../scripts/ci/native_platforms.py). A report containing only optional checks could pass. The gate also accepted reports without verifying checkout and run identity. The summary now requires required evidence and validates the recorded source and workflow run. | [Python negative contracts](../../scripts/ci/selftest.py) exercise an optional-only report and stale source/run, alongside a valid required check. Same-run artifacts reused during a partial rerun remain eligible. |
| P2 | VERIFIED | [Bunko file read](../../bunko/kiso/fs/fs.mio). On ARM64 a successful zero-byte regular-file read set the EOF flag for a nonempty file. The public wrapper now suppresses EOF for zero-length success and preserves native errors. The shared ARM64 emitter produces identical bytes for the ordinary image fixture. | [Native filesystem suite](../../bunko/kiso/fs/fs_test.mio) checks empty read, preserved content and real EOF. The new assertion reproduced on Darwin ARM64 baseline. |
| P2 | VERIFIED | [Binary writer](../../bunko/kiso/encoding/binary/stream.mio). A failed 64-bit patch could alter its first four bytes. A self-append could change the data length it was using, and a length-prefixed self-append could leave only its prefix. Capacity and range checks now precede mutation, and self-append uses the source's original length. | [Native writer tests](../../bunko/kiso/encoding/binary/stream_test.mio) compare bytes, length and error handling for partial patch, ordinary append and length-prefixed self-append. |
| P2 | VERIFIED | [JSON string parser](../../bunko/kiso/encoding/json/json.mio). Truncated escapes advanced the reported offset past input. Bounds checks now report the end of the input. | [Native JSON suite](../../bunko/kiso/encoding/json/json_test.mio) covers trailing backslash and truncated Unicode escape. |
| P2 | VERIFIED | [Logical path construction](../../bunko/kiso/path/path.mio). Leading empty elements in `join_all` created an absolute path. Joining now preserves whether a path has an explicit root. | [Native path suite](../../bunko/kiso/path/path_test.mio) covers empty, relative and explicitly absolute inputs. |
| P2 | VERIFIED | [Go formatter](../../internal/format/format.go) and [Mio formatter](../../selfhost/format/format.mio). Go and Mio disagreed on mixed separators, and Go rewrote line endings inside comments. Formatters now generate CRLF layout if the input contains CRLF and leave comment bytes untouched. | [Go test](../../internal/format/format_test.go) and [dual CLI fixtures](../../tests/formatter/verify.py) cover mixed input, preserved comments and idempotence. |
| P2 | VERIFIED | [Benchmark evidence](../../scripts/ci/thread_bench.py). Duplicate rows overwrote measurements, and the contention probe accepted incorrect worker identities or totals. Rows now have unique names and nonnegative values, and producer and consumer counts both match delivered work. | [Python benchmark contracts](../../scripts/ci/selftest.py) reject duplicate rows, negative times, unexpected workers and inconsistent totals. Existing watchdog, exit-status and work-count checks remain in use. |
| P0 | VERIFIED | [Linux AMD64 control words](../../bunko/kiso/aot/lowerlinux/mutators.mio). The allocator scaled a machine-width count before enforcing the 64 KiB slab size. The emitter now validates the count before scaling or alignment. | [Emitter-order test](../../scripts/ci/selftest.py) failed on the baseline. The [native limits fixture](../../tests/threads/control_word_limits.mio) verifies zero, the allocation limit and the next count on both normal and GC-stress builds. |
| P1 | VERIFIED | [ARM64 lowering](../../bunko/kiso/aot/lower/lower.mio), [Windows AMD64 lowering](../../bunko/kiso/aot/lowerwinrt/lowerwinrt.mio) and [native CI](../../scripts/ci/native_platforms.py). Unsupported targets could emit a thread program and the CI probe passed arbitrary runtime failures. The backends now reject the operation and the gate requires its named diagnostic with no image. | The existing thread fixture built and exited with SIGSEGV in a Linux ARM64 guest. The same fixture now fails during cross-target compilation for all four unsupported targets. The CI self-test covers an unrelated build error, watchdog expiry and unexpected compilation. |
| P3 | VERIFIED | [Native FFI guide](../../docs/ffi-abi.md) described Darwin and Linux runtime loading as absent. It now identifies the platform-specific modules and their native checks. | Darwin runtime loading passed 112 checks. Linux dynamic FFI passed 80 checks. |

The [embedded Bunko table](../../selfhost/resources/bunko_data.mio) was regenerated with the repository's Mio-native `selfhost/embed-bunko` tool after each production module group. The compiler remains pure Mio Native AOT. The repair series retains existing callable signatures, Runtime ABI RA-1 and the release bootstrap pin.

## Stabilization work already on GitHub

Branch-head ancestry, patch equivalence and the current code at affected entry points were checked independently. PR status was checked on 2026-12-01 JST.

| PR | State and relationship to the target |
| --- | --- |
| [#155](https://github.com/mio-kobo/mio/pull/155) | Merged into the reviewed SHA. Publication, global escape tracking, blocking roots and reporting changes are present. This review extends the existing rule and corpus. |
| [#115](https://github.com/mio-kobo/mio/pull/115) | Merged, head `6950c74` is an ancestor. Darwin heap-neutral opcode and bounded epoch work remains in place. |
| [#100](https://github.com/mio-kobo/mio/pull/100) | Open at `789bc4b`. Its send-only analysis and fixture variants are branch-exclusive. Target commit `49e7dc00` supplies broader canonical publication and worker checks, with `cb8909e0` for global escapes. The older send-only pass is superseded. |
| [#99](https://github.com/mio-kobo/mio/pull/99) | Open at `ccc1d0d`. Target `14f1fa8b` and #155's socket witness cover the blocking root contract, including payload validation. The original emitter and witness variants remain exclusive. |
| [#98](https://github.com/mio-kobo/mio/pull/98) | Open at `ae499e3`. The proposal's API names and allocation fixture remain exclusive. Target `57aa9111` provides `channel_new_checked`, with Darwin exhaustion and concurrent allocator witnesses in the current thread suite. |
| [#154](https://github.com/mio-kobo/mio/pull/154) | Open at `174f47d`. Its Windows AMD64 console UTF-16 path and console fixture are exclusive. Retain the independent PR for Windows console and redirected-output validation. |
| [#94](https://github.com/mio-kobo/mio/pull/94) | Open at `e188771`. The Linux ARM64 raw-syscall thread bridge, handoff changes and shutdown probe are exclusive. Current platform capability remains governed by the active backend. |
| [#126](https://github.com/mio-kobo/mio/pull/126) | Open at `c1ea328`. Syntax, executor and async lowering are exclusive to that branch. Bunko's supported Reactor/TCP async APIs are already present on the target. A new language feature needs its own design and release review. |
| [#77](https://github.com/mio-kobo/mio/pull/77) | Open at `0efcc7f`. Reference resolution/cache, capability diagnostics and scaffold commits remain exclusive. Existing release-system package managers are independent of the Bunko client proposal. |
| [#111](https://github.com/mio-kobo/mio/pull/111) | Open at `7a800e9`. The older analysis and lightweight allocation probe are exclusive. The target has a newer heap-exclusion design ledger, epoch tests and allocation probes. The lightweight regression can be evaluated independently if it adds coverage. |
| [#152](https://github.com/mio-kobo/mio/pull/152) | Open at `c851c0c`. Bounded parallelism and paired reporting are exclusive. Sequential benchmark runs here reduce competing benchmark load, with timeout observations kept outside the completion samples. |

## Validation

| Check | Result and execution scope |
| --- | --- |
| Python integration and metadata | **PASS.** `scripts/ci/selftest.py` (98), i18n generated files and tests (16), Bunko inventory (410/410 public library functions covered), parity inventory (90 entries), release-isolation source policy, distribution unit tests (74) and package-manager tests (26). Distribution and package-manager tests used Python 3.12 and PyYAML 6.0.3 to match Actions. The initial Python 3.9 runs failed on unavailable test-framework APIs and dependencies. |
| Go reference | **PASS.** `go vet ./...` and clean package runs for Go reference, lexer/parser/resolver/typechecker differentials, formatter, LSP, playground and codegen. The separate long Go-hosted bootstrap suite is **NOT_RUN**. |
| Web | **PASS.** WASM build, 458 Node differential checks and 13 Playwright checks in ARM64 Chrome. The Go and native Mochi producers independently match the Web result for the nullable witness. |
| Darwin ARM64 | **PASS.** Physical Apple M4 Pro, macOS 15.8.2. 61 native Mio package checks passed (424 cases). Linux-only FFI package execution was **NOT_RUN** there. Runtime ABI 16 PASS, native/VM differential 118 PASS and 2 NOT_APPLICABLE (stress exclusions), required thread cases, Reactor, independent Mach-O/core/GC oracles, 58 fixed C ABI checks and 112 dylib checks. The observed GC witness included 83 minor collections, 1,590 polls and 4,937 root publications. Repeat targeted suites cover all fixes added after the broad run. |
| Linux AMD64 | **PASS.** Physical Intel i7-11700K, Linux Mint 22.3. Three native repetitions for each ordinary thread case, plus the stress modes and exclusions in the suite. Runtime ABI 16 PASS and native/VM differential 118 PASS, 2 NOT_APPLICABLE. Reactor, four blocking I/O paths and 32 selected Bunko tests passed. Fixed C ABI 153 PASS, 1 SKIP (Clang absent, GCC exercised), 1 NOT_APPLICABLE (Darwin fixed ABI). Dynamic FFI 80 PASS. |
| Linux ARM64 | **PASS.** Native AArch64 execution inside an ARM64 Docker guest on Apple Silicon. Runtime ABI 16 PASS, Reactor including EINTR and an explicit compile-time thread capability check. The patched compiler's `build`, `run` and `exec` paths reject unsupported thread source or IR. |
| Darwin AMD64 | **PASS** for explicit compile-time capability rejection and **NOT_RUN** for local native Runtime ABI execution (16 cross-build results). A translated Rosetta smoke executed ordinary process spawning. |
| Windows AMD64 and Windows ARM64 | **PASS** for explicit compile-time thread rejection. Runtime ABI image generation succeeded for 16 cases per target, with execution **NOT_RUN** locally. The six-platform Native workflow tracks native runner results. |
| Fixed points and embedding | **PASS.** The SHA-256- and signature-verified Native V21 seed built the original Darwin baseline, the candidate's Darwin A/B/C/D chain and the stable-input replay below. Darwin Full B/C/D and Core B/C/D matched byte-for-byte. Linux AMD64 A/B/C/D matched byte-for-byte when built and executed on the physical Linux host. The embedded table was independently regenerated and checked by file size and SHA-256. |
| Local packaging | **PASS** for the repository's Mio-native package-only path and exact `mio`, `LICENSE`, `README.txt` allowlist. **NOT_RUN** for stable published archives, trusted hosted tag context, Chocolatey/APT installation against new public artifacts and final Sigstore publication. |
| Hosted Native, Quick, Web and Distribution workflows | Recorded on the Draft PR against `Mio-2.2.0`. Current run status and native runner outcomes come from the PR checks. Historical baseline runs apply only to their reported SHAs. |

The production Seed's immutable GitHub release attestation also verified. The seed pin was `be555a5e51380a0151c3e4b17d57dd79120123ab170dae3103146d32ab5a0c79`. The baseline Darwin Full B/C/D SHA-256 was `be96446e433c89e7c2affdb0029c1e3ed53728c588d979310f0edfb6cac2ff82`. The final native evidence records image identity and individual failed or skipped observations. [Pinned Native V21 seed release](https://github.com/mio-kobo/mio/releases/tag/bootstrap-v2.1.0-seed.1)

The Darwin Core B/C/D digest was `21156bff0b01282d071bc6cedd5208888b2dd1aa712d2462f84a55a129b52bca`. The final implementation's Darwin Full B/C/D digest was `dcd49ad29221103864a515ae539f435299aea727855eb7381cd60ee1768101ed`. Linux AMD64 A/B/C/D matched `ff05016a43781a7ece226cfb7ce094ebd9564528e30ddc524dfa4d125e433936`. The stable-input replay used the pinned seed from a committed disposable archive. Stable Darwin B/C/D matched `6d3684401fb3a7502c16a6eccd5525d798ff04b8b061cafb5057adeff9ed1305`. Darwin B and C independently rebuilt identical Linux AMD64 (`8398198eea883ac07abcad7bf363952ab4488b76a874b5dee719a6e3ef566348`) and Windows AMD64 (`d39b8eeb6dba9926f7f048dd4f0ee1ce40b65460cd3935b5797fa4f41e6dfa38`) images. These are local bootstrap artifacts. Hosted tag context and signed publication require the stable release workflow.

## Performance

Measured on the M4 Pro (Mac16,7, 14 CPUs, 24 GiB) and the physical i7-11700K (8 cores, 16 logical CPUs). The thread and FFI experiments alternate baseline and candidate on each host and preserve stdout, stderr, wall time, user and system CPU time, expected work and compiler and image hashes. The timed candidate was the implementation through `4c623bd` (Darwin B SHA-256 `d4030dbb…`, Linux B `b69c7690…`). The subsequent change checks unsupported target capabilities during lowering. The timing figures below are measurements of that identified compiler pair.

Median seconds are shown as baseline → candidate. CPU is user plus system time. The throughput workload has 400,000 channel operations and one completed sample per compiler. The other thread workloads have three completed samples per compiler.

| Host and workload | Wall seconds | CPU seconds |
| --- | ---: | ---: |
| Darwin ARM64 single-worker allocation (2M) | 1.086 → 1.082 | 1.073 → 1.073 |
| Darwin ARM64 four-worker allocation (8M) | 1.691 → 1.665 | 6.441 → 6.387 |
| Darwin ARM64 ping-pong (20K) | 0.628 → 0.627 | 0.648 → 0.643 |
| Darwin ARM64 start/join (20K) | 0.399 → 0.337 | 0.460 → 0.450 |
| Darwin ARM64 churn across batches (6,400 joins) | 0.120 → 0.118 | 0.154 → 0.155 |
| Darwin ARM64 MPMC throughput | 12.977 → 13.515 | 19.395 → 19.736 |
| Linux AMD64 single-worker allocation (2M) | 0.041 → 0.041 | 0.040 → 0.040 |
| Linux AMD64 four-worker allocation (8M) | 0.113 → 0.113 | 0.326 → 0.327 |
| Linux AMD64 ping-pong (20K) | 0.076 → 0.076 | 0.068 → 0.067 |
| Linux AMD64 start/join (20K) | 0.208 → 0.208 | 0.242 → 0.242 |
| Linux AMD64 churn across batches (6,400 joins) | 0.046 → 0.046 | 0.068 → 0.068 |
| Linux AMD64 MPMC throughput | 0.137 → 0.137 | 0.894 → 0.869 |
| Linux AMD64 self-hosted frontend-driver build (3 pairs) | 1.820 → 1.850 | 1.820 → 1.840 |

All listed thread images completed within their phase budgets. Darwin MPMC delivered 156,736–169,024 baseline and 161,920–170,560 candidate items in the separate 10-second contention probe. The measured Darwin thread images were byte-identical. The single throughput pair and small starting and wall-time differences are not evidence of a performance change. The Linux probe delivered all 200,000 items for every sample. The runner keeps timeout-censored observations outside completed samples.

Five alternating FFI pairs on Darwin yielded a 34 ms median for 100,000 typed scalar calls in both builds. The full legacy fixture's median wall time was 39.045 → 38.383 ms and CPU time was 37.420 → 36.888 ms. Linux checked scalar calls measured 13.857 → 13.792 ns/call (10 million per sample). The fixture's median whole-process wall time was 716.81 → 707.03 ms and CPU time was 716.57 → 706.83 ms.

The Linux Reactor test handled all 64 events in both runs. A three-second idle wait used 0.002 → 0.004 seconds of process CPU against 0.002 seconds without the idle interval in each run. The independent GC-stress witness and paired raw timings are retained separately from uninstrumented thread throughput.

In a separate three-pair Darwin GC-stress replay, the native ABI witness had identical stdout. Median process wall time was 1.18 → 1.16 seconds and median CPU time was 1.16 → 1.15 seconds.

## Unresolved inventory

| Priority | Status | Observation and concrete follow-up |
| --- | --- | --- |
| P0 | CONFIRMED by source, runtime outcome NOT_RUN | [Linux AMD64 descriptor table](../../bunko/kiso/aot/lowerlinux/runtime_fs.mio) uses a shared free-slot scan followed by plain stores. Files, sockets and directory allocation share the table. Review an atomic reservation and publication state together with generation checks, close/use lifetime and pinning across blocking syscalls. Validate each affected API's ordinary concurrent use before advertising a broader thread-safety contract. |
| P1 | DEFERRED | Native Windows AMD64 console Unicode behavior is tracked by #154. Its dedicated console fixture and redirected-output behavior need current Windows CI evidence. |
| P1 | DEFERRED | The Linux ARM64 thread bridge remains in #94. Native ARM64 compiler or Reactor success provides evidence for those paths. The bridge needs its own native lifecycle and GC-stress results. |
| P1 | CONFIRMED intermittent exit, cause unverified | Under concurrent full self-builds one Darwin Stage B build and one separate Darwin-to-Windows cross build exited 2 with empty output. The ARM64 runtime uses exit 2 for its allocator failure path. The failing allocation or system condition was not captured. The later isolated local stable replay passed. Preserve the separate failed attempts and compare observation builds in a dedicated memory-pressure investigation. |
| P1 | BLOCKED | Stable tagged-release attestation and repository publication are separate maintainer operations. Reuse the exact reviewed bootstrap profile and same-run inventory after the release tag and archive branch identify the accepted commit. |
| P2 | NOT_REPRODUCED | Darwin sandboxed missing-export diagnostic initially failed on seed-built Stage A. The exact baseline's Stage B passed all 112 dylib checks, including the sandboxed diagnostic. Stage A carries a runtime emitted by the older seed, and its result is excluded from current-runtime acceptance. |
| P2 | DEFERRED | Cross-platform FFI capability varies. The current scope covers checked fixture signatures. Aggregate, callback, concurrent unload and managed-library interactions outside those fixtures need separate capability evidence. |

Parallel source review covered the changed frontends, the GC/thread and native I/O paths and Bunko/FFI. The final diff was reviewed separately, including diagnostic scope, ownership checks, resource regeneration and public contracts. Stress tests and byte comparisons provide bounded observations on the cases executed.

## Repair commits

- `02ec378` ci: validate native verification and benchmark evidence
- `c6b6244` fix: follow stable worker aliases in the reference checker
- `3fd5fcb` fix: preserve comment bytes when formatting line endings
- `8145b37` fix: align self-hosted return and control flow analysis
- `2dfb7ac` fix: preserve binary writer and input handling contracts
- `f67323d` fix: recycle released Linux native buffer views
- `54cadf9` fix: retry interrupted waits for spawned Linux processes
- `071717c` fix: scope loop control to the current function
- `465534b` fix: avoid false EOF on empty file reads
- `4c623bd` fix: bound Linux control word counts before allocation
- `aa8974a` docs: describe platform specific native ffi support
- `3ed9acf` fix: reject unsupported native thread targets during lowering
- `b47896a` test: verify unsupported thread diagnostics without timing output
