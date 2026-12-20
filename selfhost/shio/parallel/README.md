# Shio parser workers

The portable CLI parses inline for every job count. A thread import changes
the native runtime even with one job. Darwin ARM64 lowering also rejects
reachable fork-based test operations in a worker image. Keep the regular
bootstrap, test runner and cross-platform compiler independent of this package.

On Linux AMD64, build an experimental CLI with a compatible Mio compiler
from the repository root. The script uses a separate staging directory and
selects the worker driver at build time.

```sh
MIO=./build/mio bash selfhost/shio/parallel/build-linux.sh
python3 selfhost/shio/parallel/bench.py ./build/mio ./build/mio-linux-amd64
python3 selfhost/shio/parallel/bench.py --package selfhost/lsp/rpc --repeats 1 \
    ./build/mio ./build/mio-linux-amd64
```

The benchmark alternates CLI and job counts in a seeded order, checks the
full output hashes within each workload and prints wall time in milliseconds.
The default fixtures contain 3 small files and 16 parser-heavy files. Measure
a real dependency graph too. The thread runtime can cost more than the parser
saves, including at one job.

## Ownership and scheduling

* The Linux driver uses workers for uncached builds with multiple jobs.
  The loader accumulates bytes during normal parsing. After consuming at
  least 32 KiB with at least four files left, it submits the remaining paths.
  Tiny packages, embedded sources and overlays skip this step.
* One lazy pool lives through the import traversal. The first eligible batch
  caps its size. Each available worker receives the next index and path.
  At most one outstanding task per live worker is allowed on average.
* The worker reads the original file once. Ownership checking cannot prove
  exclusive ownership of the imported parser result. Copy the node array
  and child arrays into fresh storage, reuse immutable values, and transfer
  the index, root and nodes with `yuzuru`. No lexer tokens or wire buffers cross
  the channel. The loader consumes slots in source order and re-parses failed
  slots inline for the usual diagnostic.
* Close both channels and join the workers before decoding Mochi. An ordinary
  function parameter connects the loader to the driver. The worker closure
  captures only the channels.
