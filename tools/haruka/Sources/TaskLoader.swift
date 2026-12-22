import Foundation

let MIN_RECOMMENDED_TEST_VECTORS = 64

// 外部采集任务契约（Mio/Mochi 编译器 Harvesting 输出的 JSON 格式）
struct SuperoptTaskTestVectorJSON: Codable {
    let in0: String      // 支持十进制或 0x 十六进制 64-bit 整数字符串
    let in1: String?
    let expected: String
}

struct SuperoptTaskJSON: Codable {
    let name: String
    let description: String
    let numInputs: Int
    let smtExpr: String
    let maxLen: Int?
    let frequency: Int?
    let baselineName: String?
    let baselineCCode: String?
    let baselineDisasm: String?
    let baselineInsnCount: Int?
    let cRefNote: String?
    let testVectors: [SuperoptTaskTestVectorJSON]?
}

private func parseUInt64Flexible(_ s: String) -> UInt64? {
    let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
    if t.hasPrefix("0x") || t.hasPrefix("0X") {
        return UInt64(t.dropFirst(2), radix: 16)
    }
    if t.hasPrefix("-0x") || t.hasPrefix("-0X") {
        if let mag = Int64(t.dropFirst(3), radix: 16) {
            return UInt64(bitPattern: -mag)
        }
        return nil
    }
    if let signed = Int64(t) {
        return UInt64(bitPattern: signed)
    }
    return UInt64(t)
}

func loadTaskFromJSON(path: String) throws -> (target: TargetSpec, suggestedMaxLen: Int?, frequency: Int?, testVectorCount: Int) {
    let data = try Data(contentsOf: URL(fileURLWithPath: path))
    let decoded = try JSONDecoder().decode(SuperoptTaskJSON.self, from: data)

    var vectors: [TestVector] = []
    if let rawVecs = decoded.testVectors {
        for v in rawVecs {
            guard let i0 = parseUInt64Flexible(v.in0),
                  let exp = parseUInt64Flexible(v.expected) else { continue }
            let i1 = v.in1.flatMap(parseUInt64Flexible) ?? 0
            vectors.append(TestVector(in0: i0, in1: i1, expected: exp))
        }
    }

    if vectors.count < MIN_RECOMMENDED_TEST_VECTORS {
        fputs(
            "⚠️ 警告：外部任务 '\(decoded.name)' 仅提供 \(vectors.count) 组 testVectors（建议 >= \(MIN_RECOMMENDED_TEST_VECTORS) 组边界向量），Stage 1 GPU 可能放过假阳性；请在导出端补齐 0/±1/INT64_MIN/INT64_MAX/单 bit 等边界用例。\n",
            stderr
        )
    }

    let baseC = decoded.baselineCCode ?? """
    static inline uint64_t bench_baseline(uint64_t x, uint64_t y) {
        (void)y;
        return x;
    }
    """

    let target = TargetSpec(
        name: decoded.name,
        description: decoded.description,
        numInputs: decoded.numInputs,
        eval: { _, _ in 0 },
        smtExpr: decoded.smtExpr,
        baselineName: decoded.baselineName ?? "baseline_\(decoded.name)",
        baselineCCode: baseC,
        seedPool: [],
        cRefNote: decoded.cRefNote,
        precomputedTests: vectors.isEmpty ? nil : vectors,
        baselineDisasm: decoded.baselineDisasm,
        baselineInsnCount: decoded.baselineInsnCount
    )
    return (target, decoded.maxLen, decoded.frequency, vectors.count)
}

func writeSampleTaskJSON(to path: String) throws {
    let vals = Array(coreBoundaryValues().prefix(64))
    let vectors = vals.map { v -> SuperoptTaskTestVectorJSON in
        let sx = Int64(bitPattern: v)
        let mask = sx >> 63
        let out = UInt64(bitPattern: (sx ^ mask) &- mask)
        return SuperoptTaskTestVectorJSON(
            in0: String(format: "0x%016llx", v),
            in1: "0",
            expected: String(format: "0x%016llx", out)
        )
    }

    let sample = SuperoptTaskJSON(
        name: "abs_i64_harvested",
        description: "Mio/Mochi IR 采集示例：无分支 64-bit abs（64 组边界向量）",
        numInputs: 1,
        smtExpr: "(let ((mask (bvashr r0 (_ bv63 64)))) (bvsub (bvxor r0 mask) mask))",
        maxLen: 5,
        frequency: 12450,
        baselineName: "baseline_abs_i64",
        baselineCCode: """
        static inline uint64_t bench_baseline(uint64_t x, uint64_t unused) {
            (void)unused;
            int64_t sx = (int64_t)x;
            int64_t mask = sx >> 63;
            return (uint64_t)((sx ^ mask) - mask);
        }
        """,
        baselineDisasm: "asr x2,x0,#63; eor x0,x0,x2; sub x0,x0,x2",
        baselineInsnCount: 3,
        cRefNote: "ARM64 硬件条件取反对照：cmp x0, #0; cneg x0, x0, lt",
        testVectors: vectors
    )
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let data = try encoder.encode(sample)
    let url = URL(fileURLWithPath: path)
    try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    try data.write(to: url, options: .atomic)
}
