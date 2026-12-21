import Foundation

// 目标函数规格定义（支持 abs_i64 / clamp_nonneg / tag_unbox 及外部 JSON 任务）
struct TargetSpec {
    let name: String
    let description: String
    let numInputs: Int
    let eval: (UInt64, UInt64) -> UInt64
    let smtExpr: String           // 可选 Z3 64-bit bitvector 规格表达式（输入变量 r0, r1）
    let baselineName: String
    let baselineCCode: String     // 用于 ARM64 微基准对比的基线 C 实现
    let seedPool: [Candidate]     // 仅用于加速变异探索的常见骨架种子（不含直接作弊答案）
    let cRefNote: String?         // 额外参考实现说明（如硬件 cneg）
    var precomputedTests: [TestVector]? = nil
    var baselineDisasm: String? = nil
    var baselineInsnCount: Int? = nil
}

// 默认目标：无分支位运算 abs_i64(x)（INT64_MIN 按二补码回绕）
func makeAbsI64Target() -> TargetSpec {
    let skeleton1 = makeCandidate([
        DecodedInsn(op: .sar, dst: 2, src1: 0, useImm: true, rhs: 3), // sar r2, r0, #63
    ])
    let skeleton2 = makeCandidate([
        DecodedInsn(op: .sar, dst: 2, src1: 0, useImm: true, rhs: 3),
        DecodedInsn(op: .add, dst: 3, src1: 0, useImm: false, rhs: 2),
        DecodedInsn(op: .nop, dst: 0, src1: 0, useImm: false, rhs: 0),
    ])

    let smt = """
    (let ((mask (bvashr r0 (_ bv63 64))))
      (bvsub (bvxor r0 mask) mask))
    """

    let baselineC = """
    static inline uint64_t bench_baseline(uint64_t x, uint64_t unused) {
        (void)unused;
        int64_t sx = (int64_t)x;
        int64_t mask = sx >> 63;
        return (uint64_t)((sx ^ mask) - mask);
    }
    """

    return TargetSpec(
        name: "abs_i64",
        description: "无分支 64-bit 绝对值 abs_i64(x)（INT64_MIN 按二补码回绕）",
        numInputs: 1,
        eval: { x, _ in
            let sx = Int64(bitPattern: x)
            let mask = sx >> 63
            return UInt64(bitPattern: (sx ^ mask) &- mask)
        },
        smtExpr: smt,
        baselineName: "baseline_branchless_xor_sub",
        baselineCCode: baselineC,
        seedPool: [skeleton1, skeleton2],
        cRefNote: "ARM64 硬件条件取反对照：cmp x0, #0; cneg x0, x0, lt（2 条指令，已加入 ISA 搜索空间）",
        baselineDisasm: "asr x2,x0,#63; eor x0,x0,x2; sub x0,x0,x2",
        baselineInsnCount: 3
    )
}

// 预留扩展接口：clamp_nonneg(x) = max(x, 0)
func makeClampNonnegTarget() -> TargetSpec {
    let smt = "(ite (bvslt r0 (_ bv0 64)) (_ bv0 64) r0)"
    let baselineC = """
    static inline uint64_t bench_baseline(uint64_t x, uint64_t unused) {
        (void)unused;
        int64_t sx = (int64_t)x;
        int64_t mask = ~(sx >> 63);
        return (uint64_t)(sx & mask);
    }
    """
    return TargetSpec(
        name: "clamp_nonneg",
        description: "无分支下界截断 max(x, 0)（支持 cmp/csel 原生搜索）",
        numInputs: 1,
        eval: { x, _ in
            let sx = Int64(bitPattern: x)
            return UInt64(bitPattern: sx < 0 ? 0 : sx)
        },
        smtExpr: smt,
        baselineName: "baseline_clamp_nonneg",
        baselineCCode: baselineC,
        seedPool: [],
        cRefNote: nil,
        baselineDisasm: "asr x2,x0,#63; bic x0,x0,x2",
        baselineInsnCount: 2
    )
}

// 预留扩展接口：低 1-bit 为 tag 的算术右移解包 x >>s 1
func makeTagUnboxTarget() -> TargetSpec {
    let smt = "(bvashr r0 (_ bv1 64))"
    let baselineC = """
    static inline uint64_t bench_baseline(uint64_t x, uint64_t unused) {
        (void)unused;
        return (uint64_t)(((int64_t)x) >> 1);
    }
    """
    return TargetSpec(
        name: "tag_unbox",
        description: "带 1-bit tag 的有符号整数解包 x >>s 1（Mio/Mochi 预留接口）",
        numInputs: 1,
        eval: { x, _ in
            return UInt64(bitPattern: Int64(bitPattern: x) >> 1)
        },
        smtExpr: smt,
        baselineName: "baseline_tag_unbox",
        baselineCCode: baselineC,
        seedPool: [],
        cRefNote: nil,
        baselineDisasm: "asr x0,x0,#1",
        baselineInsnCount: 1
    )
}

func resolveTarget(name: String) -> TargetSpec {
    switch name {
    case "abs_i64":      return makeAbsI64Target()
    case "clamp_nonneg": return makeClampNonnegTarget()
    case "tag_unbox":    return makeTagUnboxTarget()
    default:
        fputs("警告：未知目标 '\(name)'，回退到默认目标 abs_i64\n", stderr)
        return makeAbsI64Target()
    }
}

// 固定种子 PRNG（SplitMix64），保证结果完全可复现
struct SplitMix64 {
    var state: UInt64
    mutating func next() -> UInt64 {
        state &+= 0x9e3779b97f4a7c15
        var z = state
        z = (z ^ (z >> 30)) &* 0xbf58476d1ce4e5b9
        z = (z ^ (z >> 27)) &* 0x94d049bb133111eb
        return z ^ (z >> 31)
    }
}

// 必须包含的边界值集合
func coreBoundaryValues() -> [UInt64] {
    let signed: [Int64] = [
        0, 1, -1, 2, -2, 3, -3, 7, -7, 10, -10, 63, -63, 64, -64,
        Int64.max, Int64.min, Int64.max - 1, Int64.min + 1,
        Int64(Int32.max), Int64(Int32.min),
        Int64(Int32.max) + 1, Int64(Int32.min) - 1,
        0x5555_5555_5555_5555, -0x5555_5555_5555_5555,
        0x0000_0000_FFFF_FFFF, -0x0000_0000_FFFF_FFFF
    ]
    var vals = signed.map { UInt64(bitPattern: $0) }
    for b in 0..<64 {
        vals.append(UInt64(1) << b)
        vals.append(~(UInt64(1) << b))
    }
    return vals
}

// 生成测试集（GPU 端 >= 256 组，CPU 端 >= 10,000 组；若来自外部 JSON 任务则复用预计算测试向量）
func buildTestSuite(target: TargetSpec, count: Int, seed: UInt64) -> [TestVector] {
    if let pre = target.precomputedTests, !pre.isEmpty {
        return pre
    }
    var rng = SplitMix64(state: seed)
    let boundaries = coreBoundaryValues()
    var suite: [TestVector] = []
    suite.reserveCapacity(max(count, boundaries.count))

    for v in boundaries {
        let in1 = target.numInputs >= 2 ? rng.next() : 0
        suite.append(TestVector(in0: v, in1: in1, expected: target.eval(v, in1)))
    }
    while suite.count < count {
        let in0 = rng.next()
        let in1 = target.numInputs >= 2 ? rng.next() : 0
        suite.append(TestVector(in0: in0, in1: in1, expected: target.eval(in0, in1)))
    }
    return suite
}
