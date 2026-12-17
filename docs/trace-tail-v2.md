# Mio bounded trace header, version 2

The `kiso/encoding/mttd` package encodes and decodes the 320-byte `MIOTTD02` header. A producer owns four circular event buffers. Separate capacities let a program retain critical events when allocation or lock traffic is high. The native recording commands currently produce [V1 files](runtime-flight-recorder.md).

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
