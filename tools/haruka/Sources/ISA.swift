import Foundation

// 需与 Shaders/SuperoptKernel.metal 完全一致
let MAX_SEQ_LEN = 8
let NUM_CONSTS = 8

enum Op: UInt32, CaseIterable {
    case nop    = 0
    case mov    = 1
    case add    = 2
    case sub    = 3
    case mul    = 4
    case shl    = 5
    case shr    = 6
    case sar    = 7
    case and    = 8
    case or     = 9
    case xor    = 10
    case neg    = 11
    case not    = 12
    case cmp_lt = 13  // 设置隐式条件标志 ltFlag = (int64(src1) < int64(rhs))
    case cneg   = 14  // 条件取反：dst = ltFlag ? -src1 : src1
    case csel   = 15  // 条件选择：dst = ltFlag ? src1 : rhs

    var mnemonic: String {
        switch self {
        case .nop:    return "nop"
        case .mov:    return "mov"
        case .add:    return "add"
        case .sub:    return "sub"
        case .mul:    return "mul"
        case .shl:    return "shl"
        case .shr:    return "shr"
        case .sar:    return "sar"
        case .and:    return "and"
        case .or:     return "or"
        case .xor:    return "xor"
        case .neg:    return "neg"
        case .not:    return "not"
        case .cmp_lt: return "cmp_lt"
        case .cneg:   return "cneg"
        case .csel:   return "csel"
        }
    }

    var writesGPR: Bool {
        return self != .nop && self != .cmp_lt
    }

    var readsFlag: Bool {
        return self == .cneg || self == .csel
    }

    var writesFlag: Bool {
        return self == .cmp_lt
    }

    var usesRhsOperand: Bool {
        switch self {
        case .nop, .mov, .neg, .not, .cneg: return false
        default: return true
        }
    }
}

// 与 MSL 共享的 64-bit 常量表
let CONST_TABLE: [Int64] = [0, 1, -1, 63, 2, 31, 62, 10]

// 单条指令解包视图
struct DecodedInsn: Equatable {
    let op: Op
    let dst: Int
    let src1: Int
    let useImm: Bool
    let rhs: Int   // useImm == false 时为寄存器编号 0..3，否则为 CONST_TABLE 下标

    var raw: UInt32 {
        return packInsn(op: op, dst: dst, src1: src1, useImm: useImm, rhs: rhs)
    }

    var immValue: Int64 {
        return CONST_TABLE[rhs & 7]
    }

    var writesGPR: Bool { op.writesGPR }
    var readsFlag: Bool { op.readsFlag }
    var writesFlag: Bool { op.writesFlag }
    var usesRhsOperand: Bool { op.usesRhsOperand }

    // 可读反汇编字符串
    var disasm: String {
        switch op {
        case .nop:
            return "nop"
        case .mov, .neg, .not:
            return "\(op.mnemonic) r\(dst), r\(src1)"
        case .cmp_lt:
            let rhsStr = useImm ? "#\(immValue)" : "r\(rhs & 3)"
            return "cmp r\(src1), \(rhsStr)"
        case .cneg:
            return "cneg r\(dst), r\(src1), lt"
        case .csel:
            let rhsStr = useImm ? "#\(immValue)" : "r\(rhs & 3)"
            return "csel r\(dst), r\(src1), \(rhsStr), lt"
        default:
            let rhsStr = useImm ? "#\(immValue)" : "r\(rhs & 3)"
            return "\(op.mnemonic) r\(dst), r\(src1), \(rhsStr)"
        }
    }
}

func packInsn(op: Op, dst: Int, src1: Int, useImm: Bool, rhs: Int) -> UInt32 {
    return (op.rawValue & 0xF)
        | (UInt32(dst & 0x3) << 4)
        | (UInt32(src1 & 0x3) << 6)
        | (UInt32(useImm ? 1 : 0) << 8)
        | (UInt32(rhs & 0xF) << 9)
}

func decodeInsn(_ inst: UInt32) -> DecodedInsn {
    let op = Op(rawValue: inst & 0xF) ?? .nop
    let dst = Int((inst >> 4) & 0x3)
    let src1 = Int((inst >> 6) & 0x3)
    let useImm = ((inst >> 8) & 0x1) != 0
    let rhs = Int((inst >> 9) & 0xF)
    return DecodedInsn(op: op, dst: dst, src1: src1, useImm: useImm, rhs: rhs)
}

// 与 MSL 对齐的测试向量结构 (32 bytes)
struct TestVector {
    var in0: UInt64
    var in1: UInt64
    var expected: UInt64
    var _pad: UInt64 = 0
}

// 与 MSL 对齐的候选结构 (48 bytes)
struct Candidate {
    var insns: (UInt32, UInt32, UInt32, UInt32, UInt32, UInt32, UInt32, UInt32) = (0, 0, 0, 0, 0, 0, 0, 0)
    var len: UInt32 = 0
    var seedId: UInt32 = 0
    var score: UInt32 = 0
    var _pad: UInt32 = 0

    func getInsn(_ idx: Int) -> UInt32 {
        switch idx {
        case 0: return insns.0
        case 1: return insns.1
        case 2: return insns.2
        case 3: return insns.3
        case 4: return insns.4
        case 5: return insns.5
        case 6: return insns.6
        case 7: return insns.7
        default: return 0
        }
    }

    mutating func setInsn(_ idx: Int, _ val: UInt32) {
        switch idx {
        case 0: insns.0 = val
        case 1: insns.1 = val
        case 2: insns.2 = val
        case 3: insns.3 = val
        case 4: insns.4 = val
        case 5: insns.5 = val
        case 6: insns.6 = val
        case 7: insns.7 = val
        default: break
        }
    }

    var instructionList: [DecodedInsn] {
        (0..<Int(len)).map { decodeInsn(getInsn($0)) }
    }

    var canonicalKey: [UInt32] {
        (0..<Int(len)).map { getInsn($0) }
    }

    var disasmSingleLine: String {
        instructionList.map { $0.disasm }.joined(separator: "; ")
    }

    var disasmMultiline: String {
        instructionList.enumerated().map { "    [\($0.offset)] \($0.element.disasm)" }.joined(separator: "\n")
    }
}

// 与 MSL 对齐的搜索参数结构 (32 bytes)
struct SearchParams {
    var maxLen: UInt32
    var numTests: UInt32
    var maxOutputs: UInt32
    var baseSeed: UInt32
    var mode: UInt32
    var numSeeds: UInt32
    var numInputs: UInt32
    var _pad: UInt32 = 0
}

// CPU 端精确解释执行候选序列（64-bit 补码回绕语义 + 隐式 ltFlag）
func execCandidateCPU(_ cand: Candidate, in0: UInt64, in1: UInt64 = 0) -> UInt64 {
    var r: [UInt64] = [in0, in1, 0, 0]
    var ltFlag = false
    for i in 0..<Int(cand.len) {
        let d = decodeInsn(cand.getInsn(i))
        let a = r[d.src1]
        let b = d.useImm ? UInt64(bitPattern: d.immValue) : r[d.rhs & 3]
        let sh = b & 63
        switch d.op {
        case .nop:    break
        case .mov:    r[d.dst] = a
        case .add:    r[d.dst] = a &+ b
        case .sub:    r[d.dst] = a &- b
        case .mul:    r[d.dst] = a &* b
        case .shl:    r[d.dst] = a << sh
        case .shr:    r[d.dst] = a >> sh
        case .sar:
            let signed = Int64(bitPattern: a) >> Int64(sh)
            r[d.dst] = UInt64(bitPattern: signed)
        case .and:    r[d.dst] = a & b
        case .or:     r[d.dst] = a | b
        case .xor:    r[d.dst] = a ^ b
        case .neg:    r[d.dst] = 0 &- a
        case .not:    r[d.dst] = ~a
        case .cmp_lt: ltFlag = Int64(bitPattern: a) < Int64(bitPattern: b)
        case .cneg:   r[d.dst] = ltFlag ? (0 &- a) : a
        case .csel:   r[d.dst] = ltFlag ? a : b
        }
    }
    return r[0]
}

// 辅助：构造 Candidate（用于基线或初始变异种子）
func makeCandidate(_ list: [DecodedInsn], seedId: UInt32 = 0) -> Candidate {
    var c = Candidate()
    c.len = UInt32(min(list.count, MAX_SEQ_LEN))
    c.seedId = seedId
    c.score = c.len
    for i in 0..<Int(c.len) {
        c.setInsn(i, list[i].raw)
    }
    return c
}
