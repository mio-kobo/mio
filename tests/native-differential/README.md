# Native differential corpus

The VM / native differential programs formerly embedded in the Go harness `internal/aot/linux_purelower_test.go`
(`pureLowerPrograms`), now plain Mio files run on every native target by
`tests/runtime-abi/run.py --suite differential` (called from `scripts/ci/native_platforms.py`).

`<name>.expected` is the reference VM's stdout (`tests/windows-amd64/refvm`), `<name>.exit` its exit class (`0` or
`nonzero`). A native image must print exactly the same bytes and have the same exit class, in the default
configuration and built with `mio build --gc-stress`. `gc_garbage` and `gc_keeps_live_data` run in the default
configuration only (quadratic under per-allocation collection, as in the former Go harness); they are reported
`NOT_APPLICABLE` for `--gc-stress`, never PASS.

Cases in `cases/compile-errors` must fail before execution. Each `.diagnostic`
file records the expected diagnostic code, line, and column as a JSON array.
The runner compares the structured diagnostic from the native build and the
Go reference checker.

## WASI preview1

Build the self-hosted CLI with the native seed, then run the same transcript,
exit-class and compile-diagnostic fixtures under Node WASI. The runner also
checks float output and array capacity fixtures in `wasi-cases`.

```sh
TMPDIR=/tmp ./bootstrap/seeds/native-v21/mio-v2.1.0-darwin-arm64 build selfhost/cli --bunko-root bunko -o /tmp/mio-wasi
node --no-warnings tests/native-differential/run-wasi.mjs /tmp/mio-wasi
```

Pass case names after the compiler to select specific fixtures. Pass
`--include-slow-stress` to include both large-heap cases in the per-allocation
GC run. The runner checks each emitted module with `WebAssembly.validate`.
The GitHub Actions WASI workflow includes both large-heap cases and triggers on
pull requests that touch the backend, its shared dependencies, or the fixtures.

```sh
/tmp/mio-wasi build program.mio --target=wasm32-wasi -o program.wasm
/tmp/mio-wasi build program.mochi --target=wasm32-wasi --gc-stress -o program.wasm
node --no-warnings tests/native-differential/run-wasi.mjs --run program.wasm
```
