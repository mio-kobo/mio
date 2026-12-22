# Six-platform parity matrix

Generated from `docs/parity/matrix.json` by `scripts/ci/parity_matrix.py render`; do not edit by hand.

Evidence: https://github.com/mio-kobo/mio/actions/runs/42969371443, head `d265bb0`. PR #72 head after merging Mio-2.2.0; Mio-2.2.0 at 94316df additionally contains the async session's reactor (#75): its CI evidence is its own PR run; darwin-arm64 groups I, J and K cite their own run 43166577034 (PR #92 head c5b3b54, macos-15). Group D covers compiler variants. Stable archives ship for darwin-arm64, linux-amd64 and windows-amd64. Darwin AMD64 groups I, J and K cite native run 50595414228 (draft PR #219 head b948e96d, macos-15-intel).

Only **VALIDATED_BY_CI** counts toward parity (native execution on that platform). UNSUPPORTED, NOT_RUN, IN_PROGRESS and BLOCKED never do.

| feature | linux-amd64 | linux-arm64 | darwin-amd64 | darwin-arm64 | windows-amd64 | windows-arm64 |
|---|---|---|---|---|---|---|
| A native compiler build | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| B native CLI | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| C self-hosting fixed point | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| D Full and Core compiler validation | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| E runtime ABI | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| F GC correctness | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| G memory management and root tracking | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| H blocking TCP | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| I native multithreading | VALIDATED | IMPLEMENTED | VALIDATED | VALIDATED | IMPLEMENTED | IMPLEMENTED |
| J thread synchronisation | VALIDATED | IMPLEMENTED | VALIDATED | VALIDATED | IMPLEMENTED | IMPLEMENTED |
| K channels | VALIDATED | IMPLEMENTED | VALIDATED | VALIDATED | IMPLEMENTED | IMPLEMENTED |
| L nonblocking TCP | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| M Reactor / event loop | VALIDATED | VALIDATED | VALIDATED | VALIDATED | UNSUPPORTED | UNSUPPORTED |
| N error handling and resource lifecycle | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |
| O standard library behaviour | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED | VALIDATED |

## Parity backlog (11 entries)

* **linux-arm64 / I native multithreading** (IMPLEMENTED): Native CI evidence for this baseline is pending. Next: Record a passing Linux ARM64 native CI run
* **linux-arm64 / J thread synchronisation** (IMPLEMENTED): Native CI evidence for this baseline is pending. Next: Record a passing Linux ARM64 native CI run
* **linux-arm64 / K channels** (IMPLEMENTED): Native CI evidence for this baseline is pending. Next: Record a passing Linux ARM64 native CI run
* **windows-amd64 / I native multithreading** (IMPLEMENTED): Local Windows 10 22H2 x64 run passed 46 build variants and 122 executions on an i7-11700K. Hosted CI evidence is pending. Next: Record a passing Windows AMD64 native CI run
* **windows-amd64 / J thread synchronisation** (IMPLEMENTED): Local Windows 10 22H2 x64 run passed 46 build variants and 122 executions on an i7-11700K. Hosted CI evidence is pending. Next: Record a passing Windows AMD64 native CI run
* **windows-amd64 / K channels** (IMPLEMENTED): Local Windows 10 22H2 x64 run passed 46 build variants and 122 executions on an i7-11700K. Hosted CI evidence is pending. Next: Record a passing Windows AMD64 native CI run
* **windows-amd64 / M Reactor / event loop** (UNSUPPORTED): Fails closed; CI records NOT_RUN (never PASS). Owned by the async session: wait for its Phase D PR before building non-Linux backends here. Next: after the async session's backend PR for this target
* **windows-arm64 / I native multithreading** (IMPLEMENTED): Verified locally on native Windows 11 24H2 ARM64 (8/8 basic/channel/alloc_lock/concurrent_alloc normal + --gc-stress); hosted CI evidence pending. Next: Record a passing Windows ARM64 native CI run
* **windows-arm64 / J thread synchronisation** (IMPLEMENTED): Verified locally on native Windows 11 24H2 ARM64 (8/8 normal + --gc-stress); hosted CI evidence pending. Next: Record a passing Windows ARM64 native CI run
* **windows-arm64 / K channels** (IMPLEMENTED): Verified locally on native Windows 11 24H2 ARM64 (channel_basic and channel_concurrent_alloc normal + --gc-stress); hosted CI evidence pending. Next: Record a passing Windows ARM64 native CI run
* **windows-arm64 / M Reactor / event loop** (UNSUPPORTED): Fails closed; CI records NOT_RUN (never PASS). Owned by the async session: wait for its Phase D PR before building non-Linux backends here. Next: after the async session's backend PR for this target
