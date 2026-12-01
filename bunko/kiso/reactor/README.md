# `kiso/reactor`

Mio's readiness reactor watches nonblocking IPv4 sockets. Linux AMD64 and ARM64 use level-triggered epoll with an eventfd for wakeups. Darwin AMD64 and ARM64 use kqueue with an EVFILT_USER wake event. Both Windows targets return `ReactorError.Unsupported` from `open()`. The platform matrix and native evidence are in [async networking](../../../docs/async-networking.md).

Use the reactor to wait for a pending [nonblocking TCP](../net/tcp_async/README.md) operation, then retry the operation when its socket is ready.

## Contract

| call | purpose |
|---|---|
| `open()` | create the poll and wake handles; `OpenResult{reactor, error}` (`Unsupported` where there is no backend) |
| `submit(r, handle, interest)` | watch a socket handle for `readable` (1), `writable` (2) or 3; returns `SubmitResult{operation, error}` |
| `update(r, operation, handle, interest)` | change the interest of a live operation |
| `poll(r, timeout_ms, max)` | **the only blocking call**: `-1` sleeps until an event or a wake, `0` does not wait, up to `max` (1..64) events; `PollResult{events, woken, stale, error}` |
| `cancel(r, operation, handle)` | stop watching; the slot is released even if the socket was already closed |
| `current(r, event)` | is this event's operation still live? (an operation may be cancelled after `poll` returned its event) |
| `wake(r)` | make a pending or future `poll` return with `woken`; wakes coalesce |
| `close(r)` | release both kernel descriptors and invalidate every operation |

`update` and `cancel` require the operation's original socket handle. A different handle returns
`InvalidArgument` and preserves both registrations. The original handle remains valid for cancellation after its socket closes.

`Operation{id, slot, generation}`: `id` is unique within a reactor and never reused; `slot` is recycled, `generation` is not. The kernel only holds the
token `generation * 1048576 + slot + 1` (0 is the wake-up descriptor).

## Guarantees (each has a native test)

* **No stale delivery.** An event whose generation or id no longer matches a live operation (cancelled, descriptor reused, still in flight in the kernel) is dropped and counted in `stale`. A cancelled or stale `Operation` can neither update nor cancel the slot's new owner.
* **Cancellation.** After `cancel` the operation is never delivered again; cancelling twice reports `Closed`.
* **Closing.** Cancel before closing the resource; the other order is also safe (the kernel drops the registration when the descriptor closes and `cancel` still releases the slot without touching whoever got the descriptor next).
* **No lost wakeups, no busy polling.** Level-triggered readiness persists until drained to EAGAIN. `poll(r, 60, ...)` sleeps (measured >= 50 ms); 20 consecutive calls to `wake` are each observed by the next poll.
* **EINTR** (signal interruption) returns zero events early and is never an error: poll again.
* **Resources.** No raw descriptors are exposed. The reactor keeps the watched socket handle reachable while its operation is pending (a managed reference), so the collector cannot reclaim it under a pending operation (tested under `--gc-stress`). `close` frees the poll and wake descriptors; closing twice reports `Closed`.

```mio
yobu "kiso/net/tcp";
yobu "kiso/net/tcp_async";
yobu "kiso/reactor";

waza watch(listener: tcp_async.AsyncListener?) -> unit {
    moshi (listener == mu) { kaesu; }
    kaku opened = reactor.open().reactor;
    moshi (opened == mu) { kaesu; }
    kaku r = opened;
    kaku submitted = reactor.submit(r, listener.handle, reactor.readable);
    chant(submitted.error == mu);                  // hai
    chant(len(reactor.poll(r, 0, 8).events));       // 0: no connection yet, and the poll did not block
    reactor.close(r);
    tcp_async.close_listener(listener);
}

watch(tcp_async.listen(tcp.ipv4(uint8(127), uint8(0), uint8(0), uint8(1), 18082), 4).listener);
```

The thread that opens a Reactor owns its registration arrays and native resource handles. To notify a polling worker, use a readable loopback socket with a separately opened endpoint in each thread. Use a Mio Channel when the worker can wait directly on the queue.

Run `mio test bunko/kiso/reactor` for the public API. The `bunko/kiso/reactor/threaded` suite registers an independent socket as a wake event, blocks with an infinite timeout, and checks the event token, elapsed time and eight-byte signal. On Linux AMD64 the sender exercises the native write performed by `reactor_signal`. On Darwin ARM64 a socket write produces kqueue readability. The suite also runs 20 wake/poll cycles through the public API on the owning thread.

For repeated stress, GC stress, idle load and EINTR checks, run `python3 tests/reactor/run.py --mio /path/to/mio`. The driver records the intervals and event counts from the native host.
