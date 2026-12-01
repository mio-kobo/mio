# Mio 2.2.0 engineering review

## Hosted CI follow-up for PR #158

| Check | Finding and repair | Verification |
| --- | --- | --- |
| Darwin AMD64 image | The Go reference VM tried to compile a Linux descriptor test that used native process APIs. The lowering test now checks image generation in the VM, and the Linux thread driver executes the same assembled `eventfd` witness. | The three reference packages passed all 37 tests. The new driver also built and executed the witness in an emulated Linux AMD64 guest. [Original hosted failure](https://github.com/mio-kobo/mio/actions/runs/46642962985/job/142626630883) |
| Windows ARM64 OS suite | The canonical-path test opened 110 files against a 64-entry handle table. It now opens 32 files on Windows ARM64 and retains the 110-file case on Linux AMD64 to exercise three-digit descriptors. | The Linux AMD64 guest passed all eight OS tests with the original descriptor pressure. [Original hosted failure](https://github.com/mio-kobo/mio/actions/runs/46642962985/job/142626630502) |
| Linux ARM64 canonical paths | The AArch64 adapter read at most 1023 bytes and returned a truncated path as a success. It now passes the caller's buffer capacity to `readlinkat` and returns the byte count so Bunko can retry with more space. | A native AArch64 Ubuntu guest reproduced the long-path failure with the original compiler. The repaired compiler passed all eight OS tests, including the same long-path regression. |

## Native follow-up at `fac30e17`

This follow-up reviewed `fac30e17ac4626ad085dd051aa549a206391daeb`, the merge
of #157 into `Mio-2.2.0`. It carries forward the audits in #156 and #157 and
verifies the new patch against a fresh baseline. The supplied physical Linux
AMD64 host ran Linux binaries. The Darwin ARM64 host ran a compiler built
with the pinned Native V21 seed.

### Reviewed scope

The review traced the Go and Mio frontend through argument binding, alias
summaries, ownership checks, LSP, and compiled execution. It inspected Linux
descriptor allocation, lookup, close, directory refills, and GC blocking
transitions. It also inspected TCP and Reactor handle ownership, Linux path
resolution, the native CI report and locale contracts, embedded Bunko, and
the Full and Core bootstrap entry points. The native ABI, differential,
thread, Reactor, and FFI suites exercise related paths. Earlier sections
record the wider backend, distribution, and standard library audits.

### Findings and regression tests

| Priority | Status | Finding and repair | Reproduction and verification |
| --- | --- | --- | --- |
| P1 | VERIFIED | [Go assignment](../../internal/typecheck/program.go#L214) rejected writable parameter bindings already accepted by Mio. Both ownership summaries now retain the incoming reference independently of the parameter binding. | The baseline Go differential rejected scalar rebinding. A separate baseline Darwin build rejected a valid transfer of a fresh return value after rebinding. [Summary unit tests](../../internal/typecheck/ownership_test.go), [frontend cases](../../selfhost/typecheck/ownership_diff_test.go) and the [native/VM case](../../tests/native-differential/cases/parameter_rebinding.mio) verify scalar and reference rebinding, saved inputs, links created before rebinding, and ownership of fresh results. The runtime case prints `41, 40, 11, 22` on separate lines. |
| P1 | VERIFIED | A Linux AMD64 [directory refill](../../bunko/kiso/aot/lowerlinux/runtime_fs.mio#L668) used an active mutator state around `getdents64` and treated `EINTR` as a terminal error. Threaded refills publish the blocking state and interrupted refills retry. | The [blocking-I/O witness](../../tests/threads/blocking_io.py) delays the refill and orders the other worker's allocation checksum before the kernel result. The [directory cleanup fixture](../../tests/threads/fs_handle_cleanup.mio) checks a successful retry after an injected `EINTR` and retains its injected `EIO` and capacity checks. Before the repair, both modes lost progress until the refill returned and failed the interrupted read. Normal and GC-stress modes pass after it. |
| P1 | VERIFIED | Linux AMD64 [canonical path lowering](../../bunko/kiso/aot/lowerlinux/runtime_os.mio#L267) formatted at most two digits of an open descriptor. [Bunko OS](../../bunko/kiso/os/os.mio#L79) treated a full first buffer as a failed resolution. The formatter handles the full descriptor range and Bunko retries with a bounded larger buffer. | With 110 ordinary files open and with a nested path longer than 1024 bytes, the [OS tests](../../bunko/kiso/os/platform_test.mio) went from 6 pass and 2 fail to 8 pass. `strace` confirms an open descriptor of 114 and a complete 1222-byte path after the buffer grew to 4096 bytes. |
| P1 | VERIFIED | [Reactor](../../bunko/kiso/reactor/reactor.mio#L219) used the supplied socket without checking the socket recorded for the live operation. `update` and `cancel` validate the pair before modifying kernel registrations. The Go reference compares opaque resources by manager, slot, and generation, matching Mio token identity. | A [two-listener regression](../../bunko/kiso/reactor/reactor_test.mio) failed five assertions at baseline. The candidate returned `InvalidArgument` for mismatched calls and preserved both operations. The Linux Reactor package passed all 14 tests, including same-handle cancel after close. The [VM equality tests](../../internal/vm/comparison_test.go) cover aliases, manager identity, and slot reuse. |
| P2 | VERIFIED | The [Go signature fallback](../../internal/lsp/signature.go) and [Mio cursor scan](../../selfhost/lsp/rpc/cursor.mio) now recover the nearest call and argument index through grouping parentheses. The Mio cursor scan also follows the lexer rule that the first `*/` ends a block comment. | The grouped case failed for incomplete input in the Go baseline and complete and incomplete input in the native baseline. The comment case separately failed completion and signature help after a closed comment. [Go tests](../../internal/lsp/feature_test.go), [Mio tests](../../selfhost/lsp/rpc/signature_test.mio) and the [framed protocol driver](../../tests/lsp/protocol.py) verify both cases. |
| P2 | VERIFIED | Native acceptance used English prose for test totals, formatter import actions and shared-library rejections while inheriting the host's locale. Those English-text oracles now select their locale explicitly. | The supplied Chinese-locale host reproduced failures in the [test protocol](../../scripts/ci/native_platforms.py#L622), formatter differential and shared-library negative checks. [CI self-tests](../../scripts/ci/selftest.py) keep the test-protocol assertions with a locale-sensitive subprocess stub. The native candidate is exercised with `MIO_LANG=zh-CN`. |
| P2 | VERIFIED | [Go](../../cmd/mio/cli_help.go) and [native](../../selfhost/usage/usage.mio) help gave a space-separated form for the diagnostic format option. Both now document `--format=<format>`, which the existing parsers accept. | `mio test selfhost/theme --format json` returned exit 2 on both native hosts, while `--format=json` produced the report. Go and Mio help regressions check the displayed form. |
| P2 | VERIFIED | The [Go LSP real-project test](../../internal/lsp/real_project_test.go) now compares the definition URI with the physical path of the expected file. | The baseline race run failed when invoked through macOS `/tmp`. The same test passed through the symlink after the expected URI was resolved. The exact file identity remains asserted. |

### Existing stabilization branches

Rechecked GitHub state, branch-tip ancestry, and non-merge patch-equivalent
differences before changing code. The earlier disposition remains current for
all eleven requested branches. #115 and #155 are merged ancestors. Open
#100 (1 exclusive commit), #99 (2), and #98 (4) retain their historical
variants while the target carries the current publication, blocking socket,
and checked allocation implementations. #154 (1) retains independent
Windows console work. #94 (7) retains the Linux ARM64 thread bridge. #126
(8) retains its async proposal. #77 (11) retains its Bunko client. #111
(3) retains the allocation oracle and analysis. #152 (1) retains benchmark
parallelism. The linked descriptions below give the affected source and the
disposition of each branch.

### Linux descriptor lifetime follow-up

| Priority | Status | Invariant and evidence |
| --- | --- | --- |
| P0 | VERIFIED | Threaded Linux AMD64 [descriptor leases](../../bunko/kiso/aot/lowerlinux/runtime_descriptors.mio) retain the original descriptor for the lifetime of an FS, TCP or Reactor call. The previous generation lookup ended before the syscall. Close now marks retirement before rejecting new borrowers, and the final release closes the descriptor and frees the slot. The generation and lease transition share an atomic update. The [native eventfd fixture](../../bunko/kiso/aot/lowerlinux/descriptor_lease_test.mio) checks two live borrowers, logical retirement, final release, immediate close, duplicate close, and rejection of the old generation after the same slot is recycled. |

The [concurrency contract](../concurrency.md) gives callers logical retirement
on deferred close and the kernel result on immediate close. In-flight calls
finish under existing I/O, wake and timeout rules. Reactor control retains
both original descriptors across `epoll_ctl`. The ownership checker continues
to reject cross-thread publication of the managed Reactor. A transferable
wake capability or cancellation of arbitrary indefinite I/O would require a
separate API contract and native tests. Other filesystem metadata operations
need their own GC blocking evidence.

### Validation and performance

The initial production source and native images were frozen at
`2d72cc2d3cf1e82916beab388f834c8d61a0dbbe`. Later changes update the Go LSP
test's expected path and add the descriptor lifetime follow-up below. The
initial bundled production resources passed an independent regeneration and
exact source inventory check. Their SHA-256 is
`6aebf3e9c988162e0471b63f21b1df936124f77824e02f2951970c91548160d7`.

| Check | Result |
| --- | --- |
| Go reference and tooling | **PASS** for 29 `go test` packages, `go vet ./...`, targeted LSP, typechecker, VM and playground race runs, and the separate LSP race run from a symlinked checkout. The long supplementary Go-hosted bootstrap test was **NOT_RUN**. |
| Physical Linux AMD64 | **PASS** for the complete native driver, 446 native test cases, 16 ABI observations, 80 native differential observations and 41 reference observations. Thread lifecycle, channel, GC-stress, directory progress, Reactor and 29 example checks passed. One pipeline test is **SKIP** on this host. Two costly per-allocation stress differential modes and execution of the generated Windows PE are **NOT_APPLICABLE**. |
| Linux AMD64 FFI and libraries | **PASS** for 129 fixed C ABI, 81 dynamic library and 302 shared-library observations. Fixed C ABI records 3 **SKIP** for Clang, baseline binary comparison and the optional reference oracle. The shared-library suite records 3 **NOT_RUN** for Valgrind and baseline image comparison. |
| Physical Darwin ARM64 | **PASS** for 434 native tests across 61 groups, 16 ABI observations, 80 native differential observations, 41 reference observations, 12 LSP protocol tests, thread core and lifecycle, Reactor, 56 fixed C ABI observations, and 27 example checks. Three example observations and two differential stress modes are **NOT_APPLICABLE**. The fixed-ABI baseline image comparison is **SKIP**. The initial dylib driver invocation failed because the source archive lacked Git metadata. The same pinned source and compiler passed all 112 observations when the standalone dylib suite was replayed with Git metadata. |
| Linux ARM64 and Darwin AMD64 | **PASS** for 8 OS and 14 Reactor tests on each target. The Linux ARM64 AArch64 Ubuntu guest rebuilt the compiler with a byte-identical result. Darwin AMD64 executed those packages and 16 ABI observations under Rosetta. The longer Linux canonical-path regression exercises AMD64. |
| Playground | **PASS** for 464 Web VM and native/reference Mochi differential checks in Node. The real-browser suite is **NOT_RUN** locally. |
| CI and release infrastructure | **PASS** for 103 CI self-tests, 75 distribution tests, 26 package-manager tests, 16 i18n tests, generated catalogs, the 410/410 Bunko coverage inventory, the parity inventory and whitespace. Distribution and package-manager tests used Python 3.12 with PyYAML, as on CI. |
| Darwin ARM64 trusted origin | **PASS** for the pinned SHA-256, strict code signature and [immutable seed asset attestation](https://github.com/mio-kobo/mio/releases/tag/bootstrap-v2.1.0-seed.1). The stable-version production sandbox replay reached Full B=C=D and matching Linux AMD64 and Windows AMD64 cross-builds from B and C. |
| Local archive | **PASS** for Mio-native packaging and installation of the Darwin ARM64 candidate. The archive allowlist is `LICENSE`, `README.txt`, and `mio`. The installed compiler built an embedded-Bunko example with an empty `PATH` and the executable returned `42`. The legacy local archive filename still uses `2.0.0-dev`. Hosted stable archives, installer publication, and Sigstore signing are **NOT_RUN**. |
| Windows AMD64 and Windows ARM64 | **PASS** for 16 contract image builds per target. Execution status is **NOT_RUN** in the local ABI results for both targets. |

The Linux comparison uses the same Intel Core i7-11700K with 8 cores and 16
logical CPUs for the baseline and candidate. Darwin uses an Apple M4 Pro
with 14 logical CPUs and macOS 15.8.2. The initial Linux source-only attempt
failed the English output checks under Chinese locale, lacked the SQLite
development files, and lacked the pinned benchmark commit in Git. The
complete baseline used a checkout with pinned history, an English CLI
locale, and a private SQLite development path. The final candidate used the
same dependencies and a Chinese CLI locale. The source-only attempt remains
recorded separately from the completed checkouts.

The Linux CLI B/C/D SHA-256 is
`cef30037c756e09f7c762638c8db8feede147b938ba1cfc6d1901f15ad714bdb`.
Linux Core B/C/D matched
`02014f6f8192ae18c8978dddbe14ddb75c6058e8b7d4807ad40386cd157f03d8`.
The Darwin ARM64 CLI B/C/D SHA-256 is
`2069eabc026b423fe1747fc19378de384a9fe0f12392d5a53c7f71638a1ead20`.
Darwin Core B/C/D matched
`6776baf66d6c147357c91b649a765fcdedaaa14a5a57b29086c6f36629c9e4f8`.
The sandboxed stable-version Darwin Full B/C/D SHA-256 is
`3fe8c072e152d6e92cc06651d3fc5e94c092957d635c02f15a9728912b53b175`.

#### Paired workloads

Each row uses three completed observations per compiler. Thread runs
alternate compilers and validate their work counts. The extended workload
runner measures wall time and child CPU and keeps each transcript. The table
shows medians in seconds, measured without instrumentation.

| Linux AMD64 workload | Wall seconds, baseline → candidate | CPU seconds, baseline → candidate |
| --- | ---: | ---: |
| Single-thread allocation, 4 million | 0.082 → 0.076 | 0.076 → 0.076 |
| Four-worker allocation, 4 million total | 0.061 → 0.061 | 0.169 → 0.170 |
| Start/join, 20,000 | 0.208 → 0.208 | 0.243 → 0.242 |
| Thread churn, 6,400 joins | 0.046 → 0.046 | 0.067 → 0.068 |
| Channel ping-pong, 20,000 | 0.076 → 0.076 | 0.068 → 0.067 |
| Channel MPMC, 400,000 operations | 0.137 → 0.142 | 0.865 → 0.899 |
| GC-stress ABI case | 0.01025 → 0.01033 | 0.01017 → 0.01025 |
| Frontend-driver build | 1.859 → 1.847 | 1.859 → 1.847 |
| Scalar FFI benchmark process | 0.713 → 0.712 | 0.713 → 0.711 |

The Linux Reactor load check delivered all 1,000 events with zero stale
events and one idle wake in both runs. The three-second idle-enabled run
took 3.041 → 3.031 s wall time and 0.028 → 0.027 s CPU. The syscall injection
tests separately verified worker allocation and GC progress during blocked I/O.

| Darwin ARM64 workload | Wall seconds, baseline → candidate | CPU seconds, baseline → candidate |
| --- | ---: | ---: |
| Single-thread allocation, 4 million | 2.424 → 2.398 | 2.248 → 2.241 |
| Four-worker allocation, 4 million total | 1.757 → 1.746 | 4.667 → 4.626 |
| Start/join, 20,000 | 0.800 → 0.843 | 0.589 → 0.598 |
| Thread churn, 6,400 joins | 0.271 → 0.309 | 0.197 → 0.207 |
| Channel ping-pong, 20,000 | 1.030 → 1.005 | 0.821 → 0.740 |
| Channel MPMC, 400,000 operations | 12.350 → 12.640 | 21.645 → 22.214 |
| GC-stress ABI case | 1.139 → 1.136 | 1.127 → 1.123 |
| Frontend-driver build | 3.742 → 3.702 | 3.719 → 3.647 |

All 36 thread samples completed on each host. Each Darwin benchmark program
was byte-identical between compilers, so the timing differences measure host
variation. The Linux compiler and baseline CLI hashes are in the paired JSON.
The baseline Darwin CLI was rebuilt from `fac30e17` with the pinned seed and
its SHA-256 is `74f7a787f5447943945e05b193b7e808798c7ed25712eb41ba6eb0ab8c418806`.

#### Descriptor lifetime validation

The lifetime implementation is `ac482f0`. The native fixture and final
embedded Bunko are included at `2f656fcf0718c20b1c574b8f1d84d39a50bce1c2`.
The new embedded table SHA-256 is
`f60a1b6059bad9729e7e879b270ccf19fa1cba29de6e0a8fac5fa2878e637db6`.

| Check | Result |
| --- | --- |
| Linux AMD64 descriptor protocol | **PASS** for the native eventfd fixture, the full thread oracle with three repeats in normal and GC-stress modes where applicable, and the threaded FS capacity, EIO, and EINTR paths in both modes. The default Reactor package passed 14 tests and the threaded Reactor package passed its native wake case. A test-only mutation that omitted one release failed at the kernel close assertion. |
| Non-threaded artifact parity | **PASS** for byte-identical representative hello and descriptor cleanup images on Linux AMD64 and Darwin AMD64 before and after the lease change. |
| Darwin ARM64 | **PASS** for 20 native lowering, 14 Reactor, and 12 framed LSP tests using the compiler built from the updated source. The descriptor fixture assembled there. Its Linux ELF execution ran on the supplied AMD64 host. The updated stable-version sandbox run matched B/C/D at `f60f4edfd773e5a3372d49996a223b79d87d82cfae071acca85c9d7aa967c6bc` and verified matching cross-builds to Linux AMD64 and Windows AMD64 from Darwin B and C. |

Independent review checked all descriptor dispatch sites, including both
`epoll_ctl` handles, packed generation/count transitions, and the managed
result pin during physical close. The native fixture checks deterministic
retirement with overlapping leases. The separate threaded oracle exercises
real mutator publication, channel and blocking-I/O behavior.

The integrated Linux AMD64 driver returned **PASS** with no failed required
checks on `2f656fc`. It ran 447 native cases across 62 passing groups, 16 ABI
observations, 80 native differential observations, and 29 example checks.
The one architecture-specific pipeline skip and the baseline's fixture SKIP,
NOT_RUN, and NOT_APPLICABLE cases remained explicit. C ABI, dynamic library,
and shared library checks passed 129, 81, and 302 observations respectively.
The compiler B/C/D, Full CLI B/C/D, and Core CLI B/C/D matched at their
respective SHA-256 values:

- Compiler `2758c9ea5a78312fcd15c6c0616e90b1430943169db9c0e51aba526789e961c9`
- Full CLI `355ccdaf92a96844e7898a983c98e29d366af9d622c34e0a53c861b097db3ee9`
- Core CLI `796e6cba18e841ff8be970378d48e6b5c1f3e3bb45a8779022680b8135777bf4`

The Linux repeat isolated the lease change by pairing `2d72cc2` with
`2f656fc`. All 36 samples completed:

| Linux AMD64 workload | Wall seconds, before → after | CPU seconds, before → after |
| --- | ---: | ---: |
| Single-thread allocation | 0.076 → 0.081 | 0.076 → 0.076 |
| Four-worker allocation | 0.061 → 0.061 | 0.171 → 0.167 |
| Start/join | 0.208 → 0.213 | 0.242 → 0.246 |
| Thread churn | 0.046 → 0.046 | 0.068 → 0.069 |
| Channel ping-pong | 0.076 → 0.076 | 0.067 → 0.066 |
| Channel MPMC | 0.137 → 0.137 | 0.888 → 0.886 |

Reactor delivered all 1,000 events with zero stale events and one idle wake
in the final run. Idle-enabled wall time was 3.038 s with 0.028 s CPU. The
raw native and benchmark JSON files accompanied the worktree evidence.

The native run used the repository's Linux entry point with the reference
VM host built for the running system:

```bash
go build -o build/native/refvm ./tests/windows-amd64/refvm
python3 scripts/ci/native_platforms.py linux --refvm build/native/refvm \
  --output build/native/linux-amd64 --run-examples
```

#### Remaining inventory

| Priority | Status | Scope and next step |
| --- | --- | --- |
| P1 | DEFERRED | Shared cancellation of indefinite I/O needs a cancellation result and a transferable wake handle with an explicit owner and shutdown protocol. Verify that one owner can finish Reactor shutdown without concurrent registration-array mutation. |
| P1 | DEFERRED | Native Windows console and descriptor lifetime evidence is still needed for the independent Windows changes in the prior inventory. Windows AMD64 and ARM64 runtime execution status for this local review is **NOT_RUN**. |
| P1 | BLOCKED | Published stable installers, package-manager acceptance against new public assets, and signing require the stable tag and its corresponding distribution run. |

#### Follow-up commits

- `981f69b`, `a0a0517` repair LSP call grouping and block comment boundaries.
- `f2d959c`, `cec3fa6` repair Linux directory progress and canonical paths.
- `f8e7258`, `8c997de` repair parameter ownership parity and Reactor operation identity.
- `57e862f`, `050f995`, `cba6a19` repair test locale, CLI format help, and LSP test paths.
- `ac482f0`, `e56bf27` implement and test Linux descriptor retirement.
- `4809a3a`, `2d72cc2`, `2f656fc` regenerate the embedded Bunko table.

## Follow-up at the merged 2.2.0 tip

The follow-up reviewed `983d52fed1c3254d43786d0f621ae2b085f666cb`. This is the
merge of PR #156, which completed the original review below. The native
implementation for this follow-up is at `e12a12c`. The review used a dedicated
worktree and compared the current implementation, the PR heads, the Go
reference, and freshly built native binaries. The release assessment still
depends on hosted verification and the descriptor lifetime questions below.

### Review coverage

| Area | Reviewed interfaces and evidence |
| --- | --- |
| Frontend and tools | Expression disambiguation, nullable facts, ownership summaries, native and reference diagnostics, Web/Mochi compatibility, formatter and LSP protocol. |
| Native runtime and platform lowering | Linux AMD64 file and socket allocation, mutator transitions, descriptor error paths, directory enumeration, native threads, GC stress, Reactor, Darwin x86 syscall translation, cross-target ABI and unsupported thread gates. |
| Bunko and FFI | IO reader aliasing, Linux native buffer alignment and ticket lifetime, Darwin dylib and fixed C ABI, Linux fixed and dynamic C ABI, and standard-library native package coverage. |
| Bootstrap, packaging and CI | Pinned seed identity, signed and unsigned fixed points, embedded Bunko generation, platform report collection, Core and Full isolation, distribution and package-manager tests, and benchmark censoring. |

### Confirmed findings and regression coverage

| Priority and status | Invariant, cause and repair | Regression evidence |
| --- | --- | --- |
| P0 · VERIFIED | [Linux descriptor allocator](../../bunko/kiso/aot/lowerlinux/runtime_fs.mio#L82) now reserves a free slot atomically in threaded images and publishes it after writing the FD and generation. The previous scan allowed independent allocators to select the same slot. | [Concurrent open test](../../tests/threads/fs_concurrent_open.mio) validates 1,024 independently owned open/read/close operations across eight workers, both normally and with GC stress. The original check-then-store sequence was confirmed by source review. The regression exercises ordinary independent use. |
| P0 · VERIFIED | [Linux file open](../../bunko/kiso/aot/lowerlinux/runtime_fs.mio#L245) enters the blocking region and pins the copied path around the syscall. A FIFO open could otherwise hold up collection until its peer arrived. | [FIFO protocol](../../tests/threads/blocking_io.py) waits for the worker to enter the kernel, then requires the other mutator's allocation checksum before opening the peer. The test also verifies that the worker received the expected byte. Existing pipe, stdin poll and child wait cases remain active. |
| P1 · VERIFIED | The [Linux file and socket wrappers](../../bunko/kiso/aot/lowerlinux/runtime_fs.mio#L127) give the allocator ownership of an open FD on both success and table exhaustion. Closing a directory after an enumeration error now releases an existing FD. | [Handle cleanup](../../tests/threads/fs_handle_cleanup.mio) checks kernel descriptor counts after both capacity boundaries and an injected directory read error. The original six ordinary and GC-stress observations reported a count mismatch. The repaired backend restored the count in all six. |
| P1 · VERIFIED | [Go](../../internal/typecheck/nullable.go) and [Mio](../../selfhost/typecheck/flow.mio) check sibling branches from their common entry facts, then merge writes at the join. Before the fix, a sibling assignment could invalidate a narrowing on an independent path. | [Differential checks](../../selfhost/typecheck/typecheck_diff_test.go) cover if and match branches and invalidation after the join. Both baseline frontends emitted E0302 for valid siblings. The integrated native program printed `42, 0, 42, 0` on separate lines. |
| P1 · VERIFIED | [Both parsers](../../selfhost/parser/expression.mio#L227) require a complete type-argument list and a valid following token before committing. Incomplete attempts restore parser state so ordinary indexing can proceed. | [Parser differential](../../selfhost/parser/parser_diff_test.go) covers grouped and nested indexes alongside valid explicit generic calls and literals. The integrated native program printed `22, 22, 42` on separate lines. Successful historical parses retain their precedence. |
| P1 · VERIFIED | [Linux native memory](../../bunko/kiso/ffi/linux/memory.mio) preserves an explicit alignment across resize. The aligned path allocates before replacing the old buffer and copies the retained byte range. Ordinary buffers still use realloc. | [Native FFI memory tests](../../bunko/kiso/ffi/linux/memory_test.mio) check 1 MiB alignment, growth, shrink, retained bytes, old handles, views and error behavior. Two alignment assertions failed on the original Linux backend. The candidate passed the package's 13 tests. |
| P1 · VERIFIED | The [distribution native gate](../../.github/workflows/distribution-pr.yml) combines report evidence with all three producer job conclusions. A job can write a passing intermediate snapshot and fail after it. | [Summary cases](../../scripts/ci/selftest.py) exercise passing snapshots paired with failed, skipped and cancelled jobs. The original summary returned success in each case. [Workflow tests](../../scripts/distribution/test_workflows.py) verify that all producer conclusions reach the gate. |
| P2 · VERIFIED | [Memory Reader](../../bunko/kiso/io/io.mio) preserves unread bytes during an aliased forward-overlap copy. The backing buffer remains shared with the caller. | [IO tests](../../bunko/kiso/io/io_test.mio) cover both overlap directions and later reads. Two assertions failed against the original reader and passed with the repair. |
| P2 · VERIFIED | [Native LSP signature help](../../selfhost/lsp/rpc/signature.mio) excludes the arrow in a function type from generic closer accounting. It preserves nested callback parameters as one label. | [Signature-help regression](../../selfhost/lsp/rpc/signature_test.mio) reports two labels for the nested generic callback case. The original native response returned three. |
| P2 · VERIFIED | The [benchmark monitor](../../scripts/ci/thread_bench.py) keeps sampling asynchronous and censors completions first observed after the deadline. A slow sampler or a delayed monitor wake used to record success after the budget. | The [watchdog tests](../../scripts/ci/selftest.py) cover both cases. The old runner returned a zero exit and a completed observation in each regression. Censored output and resource observations are kept outside completion samples. |
| P2 · VERIFIED | [Darwin observation summary](../../scripts/ci/native_platforms.py) requires one completed sample with counters for every requested phase and contender. The subprocess exit alone could produce a passing row with a missing report or a partial diagnostic probe. | Summary regressions failed on both baseline cases, then passed with the gate checking report content. |

The repository's native `selfhost/embed-bunko` generator rebuilt the embedded
table after the Bunko and backend changes. The distribution suite independently
checked production module inventory, bytes and digests. The emitted Runtime ABI
and public package signatures retain their existing layouts.

### Stabilization PRs at the reviewed tip

All requested PR heads were fetched and compared with the reviewed tip.
Exclusive counts below are non-merge commits after patch-equivalent differences
are removed. PRs #115, #155 and #156 are ancestors of the reviewed target.

| Open PR | Exclusive | Disposition |
| --- | ---: | --- |
| [#100](https://github.com/mio-kobo/mio/pull/100) | 1 | Older send-only implementation. The current canonical publication checks cover start, send and worker effects. |
| [#99](https://github.com/mio-kobo/mio/pull/99) | 2 | Original blocking socket emitter and witnesses. Current source has the socket blocking and root protocol. |
| [#98](https://github.com/mio-kobo/mio/pull/98) | 4 | Alternate Channel API and limit fixtures. The target has checked Channel allocation and the control-word bound from #156. |
| [#154](https://github.com/mio-kobo/mio/pull/154) | 1 | Independent Windows Unicode console implementation and fixture remain useful for native review. |
| [#94](https://github.com/mio-kobo/mio/pull/94) | 7 | Independent Linux ARM64 thread bridge and compiler-root changes. The reviewed target rejects native thread operations on Linux ARM64 at compile time. |
| [#126](https://github.com/mio-kobo/mio/pull/126) | 8 | Async syntax, lowering and executor remain a separate language proposal. |
| [#77](https://github.com/mio-kobo/mio/pull/77) | 11 | Bunko reference client and scaffolding remain separate from distribution package managers. |
| [#111](https://github.com/mio-kobo/mio/pull/111) | 3 | Lightweight allocation oracle and historical analysis remain available for comparison with the current epoch tests. |
| [#152](https://github.com/mio-kobo/mio/pull/152) | 1 | Bounded benchmark job parallelism remains a separate experiment. The paired measurements here alternate contenders on each host. |

### Validation of the follow-up

| Check | Result |
| --- | --- |
| Go reference and tooling | **PASS** for `go vet ./...` and all ordinary `go test` packages, including Go/Mio parser, resolver and typechecker differential tests. The baseline race run passed all ordinary packages. The candidate race run passed the five targeted parser, typechecker, resolver, LSP and playground packages. The separate Go-hosted bootstrap test was **NOT_RUN**. |
| Native frontend and Web | **PASS** for the ABI and differential drivers on Darwin ARM64 and Linux AMD64, with 16 ABI and 118 differential checks per target and 2 declared stress exclusions per target. Native LSP protocol passed 10 cases, formatter parity passed 8, Web differential passed 459, and Playwright in installed ARM64 Chrome passed 13. |
| Darwin ARM64 | **PASS** for 61 Mio-native packages and 429 test cases, thread core and 36 thread program/mode checks, Reactor, 65 fixed C ABI checks and 112 dylib checks. The example suite passed 27 checks with 3 **NOT_APPLICABLE**. The Linux FFI package was **NOT_RUN** on Darwin. |
| Physical Linux AMD64 | **PASS** for 441 Mio-native tests, the thread suite with three ordinary runs per case and declared stress exclusions, Reactor, Bunko IO (6), Linux FFI package (13), and fixed and dynamic C ABI. One pipeline test was **SKIP** because it requires an AArch64 host. The dynamic suite passed 80 checks after supplying local SQLite development headers and library search paths. The initial dependency setup failed. The fixed C ABI run skipped Clang availability and the optional ordinary-binary comparison. |
| Linux ARM64 | **PASS** for the compiler cross-build and subsequent identical rebuild in a native AArch64 Linux Docker guest, 16 Runtime ABI cases and Reactor including EINTR. Native threads remain unsupported. |
| Darwin AMD64 | **PASS** for the ordinary file and directory-capacity smoke under Rosetta, including restored descriptor counts after table exhaustion. 16 ABI images built and were **NOT_RUN** for full ABI execution. Intel-native runner execution is separate evidence. |
| Windows AMD64 and Windows ARM64 | **PASS** for 16 ABI image builds per target. Native execution on both targets was **NOT_RUN** locally. The unsupported-thread diagnostic also passed for these targets, Darwin AMD64 and Linux ARM64. |
| Fixed points and trusted seed | **PASS** for pinned SHA-256, strict signature checks and GitHub release asset attestation. Official Darwin Full A/B/C/D verification passed, including exact signed and unsigned B/C/D. Darwin Core B/C/D matched, and the isolated Core/Full checks passed 25 observations. Physical Linux AMD64 A/B/C/D matched. |
| CI and distribution infrastructure | **PASS** for 102 Python self-tests, 75 distribution tests, 26 package-manager tests, the 16 i18n tests and generated catalogs, Bunko inventory coverage (410/410 library functions), parity inventory (90 entries), archive allowlist and whitespace. The native package-only tool packed and installed the current Darwin compiler. The installed compiler built and ran an embedded-Bunko smoke with an empty PATH. The legacy local archive name says 2.0.0-dev and the installed compiler identifies as 2.2.0-dev. Hosted stable archives, installers and signing were **NOT_RUN**. |

The Darwin ARM64 Full B/C/D SHA-256 is
`8b4c624beb0cf8d18c53fb94accc004db2c2b2a31463d100c73a7bcc8d3ac69e`, its unsigned
digest is `ec7e864b224c300e75699abe59e94a1c62ab33ed2be71ed51970dea1f7daf627`,
and Core B/C/D matched `d37b108dbc00a405e668bbec102ff06e6603c24892a96884dea10f0798a211d5`.
Linux AMD64 A/B/C/D matched
`b8465a0cddf4e5ccfdee239122f842947c14a042428dbb48af3d8d68d8085161`.
The pinned seed asset is verified separately. [Native V21 release](https://github.com/mio-kobo/mio/releases/tag/bootstrap-v2.1.0-seed.1)

A separate production-sandbox replay from a disposable, stable-version source
archive passed with the pinned seed. Darwin B/C/D matched
`737ee008a8274f99903643a73cf85e3171386cd13049285bdc9f10da4321be13`.
Darwin B and C independently cross-built matching Linux AMD64
(`0fcb9450439019b6ad7cf27dfc52003ee14fec2752399e667f6b0b3b6d5bc1d6`) and
Windows AMD64
(`b00bd7938627ae1c998ecb6c4965e9f46b77cf6ecfd8f9cef519e602af925618`) artifacts.

Quick, Web, Native, Distribution and Full workflows passed on the reviewed
upstream SHA. The candidate has its own required gates. [Quick](https://github.com/mio-kobo/mio/actions/runs/46568000761), [Web](https://github.com/mio-kobo/mio/actions/runs/46568000803), [Native](https://github.com/mio-kobo/mio/actions/runs/46568000839), [Distribution](https://github.com/mio-kobo/mio/actions/runs/46568000853), [Full](https://github.com/mio-kobo/mio/actions/runs/46568000955)

### Performance on the current baseline

The baseline is `983d52f`. The candidate is `e12a12c`. The Linux pair uses
compiler digests `ff05016a…` and `b8465a0c…` on a physical Intel Core i7-11700K
with 8 cores and 16 logical CPUs. The Darwin pair uses `dcd49ad2…` and
`8b4c624b…` on an Apple M4 Pro with 14 CPUs and 24 GiB. Each thread phase
alternates compiler images and checks its workload count. Raw transcripts and
JSON reports are retained with the worktree evidence. The runs include host
scheduling variation.

| Workload on Darwin ARM64, three observations per compiler | Wall seconds, baseline → candidate | CPU seconds, baseline → candidate |
| --- | ---: | ---: |
| Single-thread allocation, 2 million | 1.112 → 1.113 | 1.103 → 1.099 |
| Four-worker allocation, 8 million | 2.301 → 2.285 | 8.413 → 7.661 |
| Start/join, 20,000 | 0.425 → 0.538 | 0.551 → 0.659 |
| Thread churn, 6,400 joins | 0.174 → 0.331 | 0.209 → 0.220 |
| Channel ping-pong, 20,000 | 0.607 → 0.672 | 0.680 → 0.748 |
| Channel MPMC, 400,000 operations | 11.330 → 11.190 | 19.046 → 18.758 |
| GC-stress ABI case | 1.13 → 1.13 | 1.13 → 1.12 |
| Frontend-driver build | 3.83 → 3.62 | 3.81 → 3.59 |
| FFI benchmark process | 0.04 → 0.04 | 0.04 → 0.03 |

| Workload on Linux AMD64, three observations per compiler | Wall seconds, baseline → candidate | CPU seconds, baseline → candidate |
| --- | ---: | ---: |
| Single-thread allocation, 2 million | 0.041 → 0.041 | 0.040 → 0.040 |
| Four-worker allocation, 8 million | 0.113 → 0.113 | 0.327 → 0.326 |
| Start/join, 20,000 | 0.213 → 0.208 | 0.243 → 0.244 |
| Thread churn, 6,400 joins | 0.046 → 0.046 | 0.068 → 0.068 |
| Channel ping-pong, 20,000 | 0.076 → 0.076 | 0.067 → 0.067 |
| Channel MPMC, 400,000 operations | 0.142 → 0.137 | 0.889 → 0.883 |
| GC-stress ABI case | 0.01 → 0.01 | Below 0.01 s resolution |
| Frontend-driver build | 1.85 → 1.85 | 1.84 → 1.84 |
| FFI benchmark process | 0.71 → 0.71 | 0.70 → 0.70 |

Linux checked scalar FFI measured 14.219 → 13.787 ns per call at 10 million
calls per run. Reactor handled all 64 loopback events with zero stale events and
one idle wake in both runs. Each side used 0.002 seconds of CPU with the 500 ms
idle phase and 0.002 seconds without it.

Darwin's seven paired thread images had identical SHA-256 values for each
phase, including the start/join and churn pairs. The observed timing spread on
those workloads therefore includes changes in the host run conditions.
All 42 samples per host completed within their budgets. Darwin scalar FFI
measured 29.728 → 29.578 ms for 10,000 calls.
The separate instrumented Darwin run completed all eight observations,
including the bounded MPMC probe. Raw counter output is kept separately from
the elapsed time samples.

### Open issues

| Priority and status | Observation and next step |
| --- | --- |
| P0 · DEFERRED | Linux allocation now serializes slot reservation. The close-versus-use lifetime of a shared handle still spans FS, TCP and Reactor. Define the supported close/wake behavior and generation-checked in-flight ownership before changing descriptor retirement. Existing public ownership rules govern OS resource publication. See [concurrency contract](../concurrency.md). |
| P1 · CONFIRMED | Go rejects parameter rebinding and native Mio executes it. A scalar assignment to a parameter verifies the difference independently. The incoming reference effect may change when a parameter binding detaches, so align the semantics and audit incoming argument identity in both ownership summaries before widening acceptance. See [Go assignment](../../internal/typecheck/program.go#L214) and [Mio assignment](../../selfhost/typecheck/statement.mio#L122). |
| P1 · DEFERRED | The [Windows AMD64 allocator](../../bunko/kiso/aot/lowerwinrt/runtime_fs.mio#L115) has a separate table-exhaustion cleanup path. Review Win32 handle ownership for files and directory searches and measure process handle counts on a Windows runner. Source observation only. |
| P1 · BLOCKED | Stable tag verification, public installer installation and release attestations require a stable release operation with its own approved source and tag. This review is a draft change to the archive branch. |
| P2 · DEFERRED | FFI lifetime claims remain bounded to the supported signatures, ownership rules and ordinary fixtures. Native Windows execution and supported concurrent unload or callback behavior require separate evidence. |

### Follow-up commits

- `dc25dd3` ci: require complete distribution and benchmark evidence
- `1d5e309` fix: isolate nullable facts across sibling branches
- `9dba918` fix: distinguish array indexes from explicit type arguments
- `4ba1078` fix: preserve generic callback parameters in signature help
- `ca41ea0` fix: preserve Bunko buffer copy and alignment contracts
- `ac2ed83` fix: censor benchmark completions observed after the deadline
- `e12a12c` fix: synchronize Linux descriptor allocation and release failed opens
- `38c9bc8` ci: require complete instrumented benchmark observations

## Original review merged in PR #156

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
| P1 | VERIFIED | [Linux FFI Buffer slots](../../bunko/kiso/ffi/linux/memory.mio). The merged implementation invalidates access when the root expires and preserves the view ticket for explicit release. `release_buffer(view)` reclaims the view slot. | [Owned and borrowed root tests](../../bunko/kiso/ffi/linux/memory_test.mio) verify stale view isolation and slot reuse after explicit release. |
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
