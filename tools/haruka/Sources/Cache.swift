import Foundation

// 缓存单条已验证候选（按规范化指令序列记录）
struct CachedCandidateRecord: Codable {
    let rawInsns: [UInt32]
    let disasm: String
    let status: String
    let canonicalHash: String
    let insnCount: Int?
    let nsPerOp: Double?
    let speedupVsBaseline: Double?
}

// 缓存某个目标微架构下的最优裁决记录
struct CachedBenchmarkRecord: Codable {
    let label: String
    let insnCount: Int
    let disasm: String
    let medianMs: Double
    let nsPerOp: Double
    let baselineNsPerOp: Double?
    let speedupVsBaseline: Double
    let shorterButSlowerCount: Int
}

struct HarukaCacheEntry: Codable {
    let taskKey: String
    let taskName: String
    let cpuProfile: String
    let smtExpr: String
    let baselineDisasm: String?
    let baselineInsnCount: Int?
    let updatedAt: String
    let candidates: [CachedCandidateRecord]
    let winner: CachedBenchmarkRecord?
}

struct HarukaCacheStore: Codable {
    var version: Int = 2
    var entries: [String: HarukaCacheEntry] = [:]

    static func cacheKey(cpuProfile: String, taskKey: String) -> String {
        return "\(cpuProfile)|\(taskKey)"
    }

    static func load(from path: String) -> HarukaCacheStore {
        let url = URL(fileURLWithPath: path)
        guard let data = try? Data(contentsOf: url),
              let store = try? JSONDecoder().decode(HarukaCacheStore.self, from: data) else {
            return HarukaCacheStore()
        }
        return store
    }

    func save(to path: String) {
        let url = URL(fileURLWithPath: path)
        let dir = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(self) {
            try? data.write(to: url, options: .atomic)
        }
    }
}

// 规则表导出契约（供 bunko/kiso/aot/ 按 (taskKey, cpuProfile) 索引读取）
struct PeepholeRuleEntry: Codable {
    let taskKey: String
    let taskName: String
    let cpuProfile: String
    let smtExpr: String
    let originalSeq: String
    let originalInsnCount: Int?
    let replacementSeq: String
    let replacementInsnCount: Int
    let replacementRawInsns: [UInt32]
    let baselineNsPerOp: Double
    let replacementNsPerOp: Double
    let speedupVsBaseline: Double
    let verificationStatus: String
    let canonicalHash: String
    let exportedAt: String
}

struct PeepholeRuleTable: Codable {
    var version: Int = 1
    var minSpeedupThreshold: Double = 1.03
    var updatedAt: String
    var rules: [String: PeepholeRuleEntry] = [:]

    static func ruleKey(taskKey: String, cpuProfile: String) -> String {
        return "\(taskKey)|\(cpuProfile)"
    }

    static func load(from path: String) -> PeepholeRuleTable {
        let url = URL(fileURLWithPath: path)
        guard let data = try? Data(contentsOf: url),
              let table = try? JSONDecoder().decode(PeepholeRuleTable.self, from: data) else {
            return PeepholeRuleTable(updatedAt: isoTimestampNow())
        }
        return table
    }

    func save(to path: String) {
        let url = URL(fileURLWithPath: path)
        let dir = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(self) {
            try? data.write(to: url, options: .atomic)
        }
    }
}

func makeTaskCanonicalKey(target: TargetSpec) -> String {
    let sig = "\(target.name)|inputs=\(target.numInputs)|smt=\(target.smtExpr.trimmingCharacters(in: .whitespacesAndNewlines))"
    return fnv1a64String(sig)
}

func isoTimestampNow() -> String {
    let fmt = ISO8601DateFormatter()
    return fmt.string(from: Date())
}
