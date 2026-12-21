import Foundation

// FNV-1a 64-bit 稳定哈希（用于 Souper 风格规范化键与持久化缓存）
func fnv1a64(_ bytes: [UInt8]) -> UInt64 {
    var h: UInt64 = 0xcbf29ce484222325
    for b in bytes {
        h ^= UInt64(b)
        h &*= 0x100000001b3
    }
    return h
}

func fnv1a64String(_ s: String) -> String {
    let h = fnv1a64(Array(s.utf8))
    return String(format: "%016llx", h)
}

private func isCommutative(_ op: Op) -> Bool {
    switch op {
    case .add, .mul, .and, .or, .xor: return true
    default: return false
    }
}

private func isIdempotentBinOp(_ op: Op) -> Bool {
    return op == .or || op == .and
}

// 规范化候选序列：局部代数折叠 + 幂等折叠 + 复写传播 + 反向活性 DCE + 交换律排序 + 临时寄存器重编号
func canonicalizeCandidate(_ cand: Candidate) -> (candidate: Candidate, deadRemoved: Int, key: [UInt32], hash: String) {
    // 1. 剔除 nop 与最基础的恒等指令，并统一未使用的指令字段
    var seq: [DecodedInsn] = []
    var deadRemoved = 0

    for insn in cand.instructionList {
        switch insn.op {
        case .nop:
            continue
        case .mov where insn.dst == insn.src1:
            deadRemoved += 1
            continue
        case .mov, .neg, .not, .cneg:
            seq.append(DecodedInsn(op: insn.op, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
        case .cmp_lt:
            seq.append(DecodedInsn(op: .cmp_lt, dst: 0, src1: insn.src1, useImm: insn.useImm, rhs: insn.rhs))
        case .csel:
            if !insn.useImm && insn.src1 == (insn.rhs & 3) {
                if insn.dst == insn.src1 {
                    deadRemoved += 1
                    continue
                }
                seq.append(DecodedInsn(op: .mov, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
                continue
            }
            seq.append(insn)
        case .add, .sub, .or, .xor:
            if (insn.op == .or) && !insn.useImm && insn.src1 == (insn.rhs & 3) {
                if insn.dst == insn.src1 {
                    deadRemoved += 1
                    continue
                }
                seq.append(DecodedInsn(op: .mov, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
                continue
            }
            if insn.useImm && insn.immValue == 0 {
                if insn.dst == insn.src1 {
                    deadRemoved += 1
                    continue
                }
                seq.append(DecodedInsn(op: .mov, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
                continue
            }
            seq.append(insn)
        case .and:
            if !insn.useImm && insn.src1 == (insn.rhs & 3) {
                if insn.dst == insn.src1 {
                    deadRemoved += 1
                    continue
                }
                seq.append(DecodedInsn(op: .mov, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
                continue
            }
            seq.append(insn)
        case .mul:
            if insn.useImm && insn.immValue == 1 {
                if insn.dst == insn.src1 {
                    deadRemoved += 1
                    continue
                }
                seq.append(DecodedInsn(op: .mov, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
                continue
            }
            seq.append(insn)
        case .shl, .shr, .sar:
            if insn.useImm && (UInt64(bitPattern: insn.immValue) & 63) == 0 {
                if insn.dst == insn.src1 {
                    deadRemoved += 1
                    continue
                }
                seq.append(DecodedInsn(op: .mov, dst: insn.dst, src1: insn.src1, useImm: false, rhs: 0))
                continue
            }
            seq.append(insn)
        }
    }

    // 2. 不动点优化循环：幂等折叠 + 前向复写传播 + 相邻 mov 目标下沉 + 反向活性 DCE（含 ltFlag）
    var changed = true
    while changed && !seq.isEmpty {
        changed = false

        // 2a. 折叠相邻同操作幂等指令（例如 or r2, r2, #1; or r2, r2, #1 -> or r2, r2, #1）
        if seq.count >= 2 {
            var folded: [DecodedInsn] = []
            folded.reserveCapacity(seq.count)
            for insn in seq {
                if let prev = folded.last,
                   isIdempotentBinOp(insn.op),
                   insn.op == prev.op,
                   insn.dst == prev.dst,
                   insn.src1 == prev.src1,
                   insn.dst == insn.src1,
                   insn.useImm == prev.useImm,
                   insn.rhs == prev.rhs {
                    deadRemoved += 1
                    changed = true
                    continue
                }
                folded.append(insn)
            }
            seq = folded
        }

        // 2b. 前向复写传播：记录 r_dst == r_src 映射，替换后续读操作数
        var copyOf: [Int: Int] = [:]
        for i in 0..<seq.count {
            var d = seq[i]
            let newSrc1 = copyOf[d.src1] ?? d.src1
            let newRhs = (d.usesRhsOperand && !d.useImm) ? (copyOf[d.rhs & 3] ?? (d.rhs & 3)) : d.rhs
            if newSrc1 != d.src1 || newRhs != d.rhs {
                d = DecodedInsn(op: d.op, dst: d.dst, src1: newSrc1, useImm: d.useImm, rhs: newRhs)
                seq[i] = d
                changed = true
            }
            if d.writesGPR {
                // 任何以 d.dst 作为来源的旧复写映射失效
                copyOf = copyOf.filter { $0.value != d.dst }
                copyOf.removeValue(forKey: d.dst)
                if d.op == .mov && d.dst != d.src1 {
                    copyOf[d.dst] = d.src1
                }
            }
        }

        // 2c. 反向活性分析 DCE（输出固定为 r0，同时追踪隐式 ltFlag）
        var live = Set<Int>([0])
        var flagLive = false
        var liveAfter: [Set<Int>] = Array(repeating: [], count: seq.count)
        var keep = Array(repeating: true, count: seq.count)

        for i in stride(from: seq.count - 1, through: 0, by: -1) {
            let insn = seq[i]
            liveAfter[i] = live

            if insn.op == .cmp_lt {
                if !flagLive {
                    keep[i] = false
                    deadRemoved += 1
                    changed = true
                    continue
                }
                flagLive = false
                live.insert(insn.src1)
                if !insn.useImm {
                    live.insert(insn.rhs & 3)
                }
                continue
            }

            if !insn.writesGPR || !live.contains(insn.dst) {
                keep[i] = false
                deadRemoved += 1
                changed = true
                continue
            }

            live.remove(insn.dst)
            live.insert(insn.src1)
            if insn.usesRhsOperand && !insn.useImm {
                live.insert(insn.rhs & 3)
            }
            if insn.readsFlag {
                flagLive = true
            }
        }

        // 2d. 消除冗余尾部/相邻 mov：如 xor r3, r2, r3; mov r0, r3 且 r3 在 mov 后死亡 -> xor r0, r2, r3
        var nextSeq: [DecodedInsn] = []
        nextSeq.reserveCapacity(seq.count)
        var idx = 0
        while idx < seq.count {
            if !keep[idx] {
                idx += 1
                continue
            }
            let cur = seq[idx]
            if cur.writesGPR && cur.op != .mov {
                // 寻找下一条保留指令
                var j = idx + 1
                while j < seq.count && !keep[j] { j += 1 }
                if j < seq.count {
                    let nxt = seq[j]
                    if nxt.op == .mov && nxt.src1 == cur.dst && !liveAfter[j].contains(cur.dst) {
                        let fused = DecodedInsn(
                            op: cur.op,
                            dst: nxt.dst,
                            src1: cur.src1,
                            useImm: cur.useImm,
                            rhs: cur.rhs
                        )
                        nextSeq.append(fused)
                        keep[j] = false
                        deadRemoved += 1
                        changed = true
                        idx += 1
                        continue
                    }
                }
            }
            if cur.op == .mov && cur.dst == cur.src1 {
                deadRemoved += 1
                changed = true
                idx += 1
                continue
            }
            nextSeq.append(cur)
            idx += 1
        }
        seq = nextSeq
    }

    // 3. 交换律双寄存器操作数规范排序（src1 <= rhs）
    seq = seq.map { d in
        if isCommutative(d.op) && !d.useImm {
            let r2 = d.rhs & 3
            if d.src1 > r2 {
                return DecodedInsn(op: d.op, dst: d.dst, src1: r2, useImm: false, rhs: d.src1)
            }
        }
        return d
    }

    // 4. 临时寄存器重编号（仅重映射 r2/r3 的首次定义顺序，保持 r0/r1 输入输出 ABI 不变）
    var tempMap: [Int: Int] = [:]
    var nextTemp = 2
    func mapReadReg(_ r: Int) -> Int {
        if r < 2 { return r }
        return tempMap[r] ?? r
    }
    func mapWriteReg(_ r: Int) -> Int {
        if r < 2 { return r }
        if let mapped = tempMap[r] { return mapped }
        let assigned = nextTemp
        nextTemp = min(nextTemp + 1, 3)
        tempMap[r] = assigned
        return assigned
    }

    var renumbered: [DecodedInsn] = []
    renumbered.reserveCapacity(seq.count)
    for d in seq {
        let newSrc1 = mapReadReg(d.src1)
        let newUseImm = d.useImm
        let newRhs = (!newUseImm && d.usesRhsOperand) ? mapReadReg(d.rhs & 3) : d.rhs
        let newDst = d.writesGPR ? mapWriteReg(d.dst) : 0

        var out = DecodedInsn(op: d.op, dst: newDst, src1: newSrc1, useImm: newUseImm, rhs: newRhs)
        if isCommutative(out.op) && !out.useImm && out.src1 > (out.rhs & 3) {
            out = DecodedInsn(op: out.op, dst: out.dst, src1: out.rhs & 3, useImm: false, rhs: out.src1)
        }
        renumbered.append(out)
    }

    let normalized = makeCandidate(renumbered, seedId: cand.seedId)
    let key = normalized.canonicalKey
    var rawBytes: [UInt8] = []
    rawBytes.reserveCapacity(key.count * 4)
    for w in key {
        rawBytes.append(UInt8(w & 0xFF))
        rawBytes.append(UInt8((w >> 8) & 0xFF))
        rawBytes.append(UInt8((w >> 16) & 0xFF))
        rawBytes.append(UInt8((w >> 24) & 0xFF))
    }
    let hash = fnv1a64String(rawBytes.map { String(format: "%02x", $0) }.joined())
    return (normalized, deadRemoved, key, hash)
}
