# Dual-primary CI for Mio 2.2

## Audit

The baseline is `Mio-2.2.0` at `fac30e17`. The audit covered all workflow definitions, the Quick and Full planner, module registration, the shell runner, the Python runner, and native and distribution evidence aggregation.

| Workflow | Dependencies and evidence at the baseline |
| --- | --- |
| `ci-pr.yml` | Infrastructure discovers modules, records the diff and runs quality. It fans out into Go reference, macOS supplementary and optional trusted-seed Native Verification. `Mio CI / required` checks the plan and reports against the checked-out revision and expected module set. |
| `ci-full.yml` | Trusted-ref policy pins the source and produces the Full plan. Parallel Linux and macOS reference jobs run the larger Go suite. Standalone jobs perform reference A/B/C/D bootstrap. A reusable call also ran the six-platform Native suite on PRs and merge groups. |
| `native.yml` | Linux AMD64 used the Go reference VM to bootstrap pure-Mio lowering, then ran native compiler and CLI fixed points, runtime, FFI and differential. The resulting native CLI cross-built Darwin and Windows AMD64 Stage A images. Those jobs verified SHA-256, ran their native fixed points and runtime tests, and emitted reports. Linux distribution compatibility and Windows DLL exports have separate witnesses. `Native / required` gates job results, source/run-bound reports and Bunko evidence. |
| `native-arm64.yml`, `native-darwin-amd64.yml`, `native-windows-arm64.yml` | Independent encoder and image-writer checks plus native execution on real hosts. Separate chain jobs bootstrap the compiler and CLI and run packages, ABI and differential. |
| `distribution-pr.yml` | Scope chooses PR candidate, RC, stable or wrapper regression. The disposable checkout produces versioned Core and Full compiler binaries with native B/C/D equality and embedded Bunko evidence. Candidate packaging and offline installation checks consume the exact compiler/report attempt. Stable evidence additionally requires verified trusted seed provenance. |
| `native-ffi-fixtures.yml`, `web.yml`, `windows-amd64.yml` | Independent C-host Mach-O fixtures, Chromium/Playground, and a separate Windows x64 manual or push verification route. |
| `package-manager-tests.yml`, `package-managers.yml`, `setup-mio-action.yml` | Package lifecycle, release proposals and installer/Action contracts. These validate distribution surfaces separately from native compilation. |
| `release-candidate.yml`, `release.yml` | Release preparation tests and the pinned-seed production sandbox for the frozen candidate trigger. Tagged Core/Full qualification and evidence live in the distribution workflow. |

`scripts/ci/run.sh` delegates to `runner.py`. Module manifests declare supported targets, suites, required checks, dependencies, standalone jobs and recursive `covered_by` relationships. `plan.py` uses a documentation-only plan or localized ordinary package tests when the diff is trustworthy; unknown and cross-module changes expand to full Quick. The Full Go bootstrap has a separate timeout, environment and evidence record. Trusted-seed modules and the Go-hosted native chain establish different provenance. Deferred seed verification stays `NOT_RUN`.

Quick reference unit tests overlap a subset of the Full Go repository check. Quick still delivers early feedback and its own scope/evidence gate, while Full preserves the complete reference suite, independent VM checks and self-compilation. The expensive overlap was the second execution of the Native chain from Full and the repeated source-runtime suite in the distribution candidate run. Packaging still needs the versioned compiler, its Core and Full fixed points, verified embedded Bunko behavior, and relocation and installation tests.

## Migration and new dependencies

1. Produce the Linux AMD64 native compiler and CLI fixed points once in the shared bootstrap job. Retain both-generation cross-build equality for Darwin ARM64 and Windows AMD64, Stage A hashes and existing attestation permissions. Save the bootstrap report separately from the mutable Linux report. Linux checks source, run and binary hashes before using the checkpoint.
2. Fan out after shared bootstrap. Linux AMD64 runs the remaining comprehensive native checks while macOS ARM64 runs its own independent fixed-point and runtime chain. Windows AMD64 uses the cross-built CLI for its PR smoke. Linux ARM64, Intel macOS and Windows ARM64 run their own image witness and a short native CLI build concurrently with the primary work.
3. On PR and merge-group revisions, Full keeps its reference suites and standalone bootstrap. The existing standalone Native workflow supplies native evidence once. Distribution candidates retain the required fixed points and package assertions and omit the duplicate native runtime suite.
4. Keep all six exhaustive chains in scheduled or manual Full. Stable and RC distribution jobs qualify all six at the resolved source revision. The three shipping targets still build versioned packages, with the existing stable Native Seed and artifact-attempt gates.

```text
PR / merge group
  Quick plan -> scoped evidence -> Mio CI / required
  Full policy -> Linux and macOS reference + reference bootstrap
  Native shared bootstrap -> Linux comprehensive + macOS comprehensive + Windows AMD64 smoke/DLL
  Native image workflows -> Linux ARM64 + Intel macOS + Windows ARM64 smoke
  Linux comprehensive -> Linux libc compatibility
  Native results + six reports -> Native / required
  Disposable distribution inputs -> three native packaging chains -> install evidence -> required

Scheduled Full -> immutable Mio-2.2.0 SHA -> all six native chains + two reference suites + reference bootstrap
Stable / RC -> tag/branch verification -> three shipping chains + three secondary full chains -> distribution gate
```

The static job names `Mio CI / required`, `Native / required`, and `required` remain available. The native summary requires all six reports with the correct profiles and job results. The six-column Bunko report still renders unverified secondary functions as `UNVERIFIED` on PRs and requires complete evidence for the two primary platforms. Scheduled Full and release qualification require all six columns. A passing smoke report cannot satisfy a full profile. Native Seed integrity and source/attempt checks are unchanged.

## Coverage before and after

| Coverage | PR before | PR after | Scheduled and release |
| --- | --- | --- | --- |
| Linux AMD64 and macOS ARM64 units, AOT/compiler, GC, threading, ABI, differential, regressions and examples | Comprehensive, with another Native run under Full | Comprehensive once in Native. Primary examples previously under the Full native call now run here. | Comprehensive |
| Independent Go VM, repository tests, reference A/B/C/D | Quick and Full specific evidence | Same engines, checks, scopes and evidence | Full retains both primary reference hosts and bootstrap jobs |
| Windows AMD64, Linux ARM64, Intel macOS, Windows ARM64 | Full native chains | Native CLI build or cross-built CLI, image format and architecture, version and compiled Hello World with exact output and exit, filesystem and TCP package tests, process status and unsupported managed-thread rejection. Existing image witnesses and Windows AMD64 DLL acceptance remain on PRs. | Full native compiler and CLI chains, package suite, target ABI, differential, supported reactor stress, Windows dynamic FFI and examples |
| Distribution on Linux AMD64, macOS ARM64 and Windows AMD64 | Full native tests plus reproducible versioned packaging | Core/Full B/C/D fixed points, embedded Bunko, archive, relocation, installers, offline verification and lifecycle checks. | Full native tests plus package and release evidence |
| Primary performance and long-running concurrency diagnostics | Native plus duplicate Full or distribution execution | Original Native checks and thresholds. | Original Native checks and thresholds |

The secondary work moved out of PRs includes compiler B/C/D for Linux ARM64, Intel macOS and Windows ARM64, CLI and Core B/C/D in the general Native workflow, exhaustive package runs, ABI contracts, native differential cases, long reactor checks and the Windows AMD64 interactive FFI suites. Other workflows such as C-host fixtures and package-manager lifecycle tests retain their own triggers.

## Runner time

These are job execution sums. Workflow elapsed time runs from the first job start to the last job completion and includes dependencies and runner waits during the run. It excludes initial queue time before the first job starts.

| Workflow on the #157 merge group | Measured runner minutes | Measured elapsed minutes | Estimated runner minutes with the new profiles |
| --- | ---: | ---: | ---: |
| Native | 121.7 | 70.2 | 85–100 |
| Full | 138.8 | 72.5 | 13–17 |
| PR distribution | 86.0 | 82.6 | 28–40 |
| Quick | 4.1 | 7.1 | 4–5 |
| Sum of runner time | 350.6 | — | 130–162 |

The range implies about 54–63% fewer runner minutes for these workflows in this baseline sample. The three secondary full chains took 15.9, 15.1 and 9.8 minutes. The two versions of the macOS primary job took 58.8 and 58.1 minutes. Distribution macOS took 56.6 minutes, including about 7.6 minutes for its six fixed-point builds. The estimate retains those six builds and packaging, budgets for smoke and artifact transfer, and leaves the comprehensive primary budget intact. The expected no-extra-queue critical path is the shared bootstrap followed by the macOS chain. Hosted queue delays and the Go or package-manager lanes can change which job finishes last. No hosted after-measurement is included here.

[Native #157](https://github.com/mio-kobo/mio/actions/runs/46619938027) · [Full #157](https://github.com/mio-kobo/mio/actions/runs/46619938045) · [Distribution #157](https://github.com/mio-kobo/mio/actions/runs/46619938420) · [Quick #157](https://github.com/mio-kobo/mio/actions/runs/46619938157)

## Rollout and risks

- GitHub schedules workflow definitions on the default branch, `Mio-2.1.2`. Roll out the companion change to its existing release-preparation workflow after the Mio-2.2.0 workflow exposes `workflow_call`. The original legacy Full schedule and the manual release-preparation route remain available. Verify the first scheduled invocation identifies the immutable `Mio-2.2.0` source SHA and produces all six full reports. [GitHub schedule semantics](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
- Smoke gives earlier compatibility feedback. Secondary concurrency, differential semantics and platform-specific performance issues can surface at the next full qualification.
- Artifact transfer is added to the Linux path. Linux and macOS still share a bootstrap prerequisite, so a failed producer blocks both consumers and fails the required gate.
- The current branch rules can keep the existing check names. Perform merge-queue and tagged release acceptance on GitHub before treating the routing and elapsed-time estimates as production evidence.

## Validation evidence

| Check | Local result |
| --- | --- |
| Workflow syntax and expressions | PyYAML parsed every workflow. actionlint checked the dependency and expression graph. Its only unfiltered finding is the existing `concurrency.queue` key, which was also present on the baseline. |
| Planner and package coverage | Quick resolved to the conservative full-Quick selection for an empty diff. Full retained the two standalone reference bootstrap routes. The Bunko inventory found coverage for 410 of 410 public library functions. |
| CI and distribution contracts | 104 CI self-tests, 28 CI driver tests and 76 distribution tests passed. These include checkpoint hash rejection, wrong-profile rejection, required job propagation and the Full/release workflow routes. |
| Native smoke driver | On local macOS ARM64, a freshly built signed CLI passed format, version, exact Hello World, filesystem, TCP and process checks. The report recorded the exhaustive suite as `NOT_RUN`. |
| Hosted acceptance | The six-platform release, scheduled runs and the true secondary-tier smoke on GitHub-hosted operating systems require hosted execution. The table of projected savings is based on the recorded baseline. |
