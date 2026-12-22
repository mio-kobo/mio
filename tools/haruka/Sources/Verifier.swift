import Foundation

enum VerificationStatus: String {
    case z3Proven     = "Z3 形式化证明等价 (unsat)"
    case z3Failed     = "Z3 发现反例 (sat)"
    case z3Error      = "Z3 调用异常（回退高覆盖验证）"
    case highCoverage = "高覆盖随机 + 边界验证"
}

struct VerifiedCandidate {
    let candidate: Candidate
    let status: VerificationStatus
    let passedTests: Int
    let canonicalHash: String
}

// 检测本机是否安装 z3
func findZ3Path() -> String? {
    let candidates = ["/opt/homebrew/bin/z3", "/usr/local/bin/z3", "/usr/bin/z3"]
    for p in candidates {
        if FileManager.default.isExecutableFile(atPath: p) {
            return p
        }
    }
    return nil
}

// 将候选序列翻译为 SMT-LIB2 (BitVec 64) 表达式（含 ltFlag 条件指令语义）
func candidateToSMT(_ cand: Candidate) -> String {
    var regs = ["r0", "r1", "(_ bv0 64)", "(_ bv0 64)"]
    var flagExpr = "false"
    var lets: [String] = []
    var step = 0

    for i in 0..<Int(cand.len) {
        let d = decodeInsn(cand.getInsn(i))
        if d.op == .nop { continue }
        let a = regs[d.src1]
        let b: String
        if d.useImm {
            let uv = UInt64(bitPattern: d.immValue)
            b = "(_ bv\(uv) 64)"
        } else {
            b = regs[d.rhs & 3]
        }

        if d.op == .cmp_lt {
            let fsym = "f\(step)"
            step += 1
            lets.append("(\(fsym) (bvslt \(a) \(b)))")
            flagExpr = fsym
            continue
        }

        let sh = "(bvand \(b) (_ bv63 64))"
        let expr: String
        switch d.op {
        case .nop, .cmp_lt: continue
        case .mov:  expr = a
        case .add:  expr = "(bvadd \(a) \(b))"
        case .sub:  expr = "(bvsub \(a) \(b))"
        case .mul:  expr = "(bvmul \(a) \(b))"
        case .shl:  expr = "(bvshl \(a) \(sh))"
        case .shr:  expr = "(bvlshr \(a) \(sh))"
        case .sar:  expr = "(bvashr \(a) \(sh))"
        case .and:  expr = "(bvand \(a) \(b))"
        case .or:   expr = "(bvor \(a) \(b))"
        case .xor:  expr = "(bvxor \(a) \(b))"
        case .neg:  expr = "(bvneg \(a))"
        case .not:  expr = "(bvnot \(a))"
        case .cneg: expr = "(ite \(flagExpr) (bvneg \(a)) \(a))"
        case .csel: expr = "(ite \(flagExpr) \(a) \(b))"
        }
        let sym = "s\(step)"
        step += 1
        lets.append("(\(sym) \(expr))")
        regs[d.dst] = sym
    }

    if lets.isEmpty { return regs[0] }
    var body = regs[0]
    for binding in lets.reversed() {
        body = "(let (\(binding)) \(body))"
    }
    return body
}

// 使用 Z3 检查候选是否对全部 2^64 输入等价
func verifyWithZ3(z3Path: String, target: TargetSpec, cand: Candidate) -> VerificationStatus {
    let candExpr = candidateToSMT(cand)
    let smt = """
    (set-logic QF_BV)
    (declare-const r0 (_ BitVec 64))
    (declare-const r1 (_ BitVec 64))
    (define-fun spec () (_ BitVec 64) \(target.smtExpr))
    (define-fun cand () (_ BitVec 64) \(candExpr))
    (assert (not (= spec cand)))
    (check-sat)
    """

    let tmpDir = URL(fileURLWithPath: "../../build/haruka/tmp").standardizedFileURL.path
    try? FileManager.default.createDirectory(atPath: tmpDir, withIntermediateDirectories: true)
    let tmpFile = "\(tmpDir)/haruka_z3_\(UUID().uuidString).smt2"
    defer { try? FileManager.default.removeItem(atPath: tmpFile) }

    do {
        try smt.write(toFile: tmpFile, atomically: true, encoding: .utf8)
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: z3Path)
        proc.arguments = ["-T:3", tmpFile]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = Pipe()
        try proc.run()
        proc.waitUntilExit()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        let out = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if out.hasPrefix("unsat") {
            return .z3Proven
        } else if out.hasPrefix("sat") {
            return .z3Failed
        }
        return .z3Error
    } catch {
        return .z3Error
    }
}

// CPU 二次复核 + Souper 风格规范化/DCE/复写传播/幂等折叠去重（优先保留最短序列）+ Z3 形式化验证
func verifyCandidatesOnCPU(
    rawCandidates: [Candidate],
    target: TargetSpec,
    topK: Int = 32,
    numTests: Int = 10_000,
    enableZ3: Bool = true
) -> (verified: [VerifiedCandidate], z3Path: String?, falsePositives: Int, duplicates: Int, deadOpsRemoved: Int) {
    let testSuite = buildTestSuite(target: target, count: numTests, seed: 0xC0FFEE_2026_1221)
    let hasSMT = !target.smtExpr.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    let z3Path = (enableZ3 && hasSMT) ? findZ3Path() : nil

    var seenKeys = Set<[UInt32]>()
    var uniqueList: [(cand: Candidate, hash: String)] = []
    var duplicates = 0
    var deadOpsRemoved = 0

    let canonicalized = rawCandidates.map { raw -> (cand: Candidate, hash: String, key: [UInt32], dead: Int) in
        let res = canonicalizeCandidate(raw)
        return (res.candidate, res.hash, res.key, res.deadRemoved)
    }

    let sortedCanon = canonicalized.sorted { a, b in
        if a.cand.len != b.cand.len { return a.cand.len < b.cand.len }
        return a.cand.seedId < b.cand.seedId
    }

    for item in sortedCanon {
        deadOpsRemoved += item.dead
        if item.cand.len == 0 { continue }
        if seenKeys.contains(item.key) {
            duplicates += 1
            continue
        }
        seenKeys.insert(item.key)
        uniqueList.append((item.cand, item.hash))
    }

    var falsePositives = 0
    var survivors: [VerifiedCandidate] = []

    for item in uniqueList {
        if survivors.count >= topK { break }
        let cand = item.cand
        var ok = true
        for tv in testSuite {
            let got = execCandidateCPU(cand, in0: tv.in0, in1: tv.in1)
            if got != tv.expected {
                ok = false
                break
            }
        }
        if !ok {
            falsePositives += 1
            continue
        }

        let status: VerificationStatus
        if let z3 = z3Path {
            status = verifyWithZ3(z3Path: z3, target: target, cand: cand)
            if status == .z3Failed {
                falsePositives += 1
                continue
            }
        } else {
            status = .highCoverage
        }

        survivors.append(VerifiedCandidate(
            candidate: cand,
            status: status,
            passedTests: testSuite.count,
            canonicalHash: item.hash
        ))
    }

    return (survivors, z3Path, falsePositives, duplicates, deadOpsRemoved)
}
