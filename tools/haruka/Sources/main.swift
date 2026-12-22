import Foundation
import Metal

// CLI 参数配置（Souper 风格：外部任务契约 + 持久化缓存 + 规范化去重 + 规则表导出）
struct Config {
    var targetName: String = "abs_i64"
    var taskPath: String? = nil
    var dumpSampleTaskPath: String? = nil
    var exportRulesPath: String? = nil
    var minExportSpeedup: Double = 1.03
    var cachePath: String = "../../build/haruka/haruka_cache.json"
    var cpuProfile: String = "apple-m4"
    var useCache: Bool = true
    var rebench: Bool = false
    var maxLen: Int = 5
    var randomThreads: Int = 1_048_576
    var enumThreads: Int = 288_000
    var gpuTests: Int = 256
    var cpuTests: Int = 10_000
    var topK: Int = 16
    var benchIters: Int = 20_000_000
    var benchRounds: Int = 7
    var seed: UInt32 = 0x2026_1221
    var enableZ3: Bool = true
}

func parseArgs() -> Config {
    var cfg = Config()
    let args = CommandLine.arguments
    var i = 1
    while i < args.count {
        switch args[i] {
        case "--target" where i + 1 < args.count:
            cfg.targetName = args[i + 1]; i += 1
        case "--task" where i + 1 < args.count:
            cfg.taskPath = args[i + 1]; i += 1
        case "--dump-sample-task" where i + 1 < args.count:
            cfg.dumpSampleTaskPath = args[i + 1]; i += 1
        case "--export-rules" where i + 1 < args.count:
            cfg.exportRulesPath = args[i + 1]; i += 1
        case "--min-speedup" where i + 1 < args.count:
            cfg.minExportSpeedup = max(1.0, Double(args[i + 1]) ?? 1.03); i += 1
        case "--cache" where i + 1 < args.count:
            cfg.cachePath = args[i + 1]; i += 1
        case "--cpu-profile" where i + 1 < args.count:
            cfg.cpuProfile = args[i + 1]; i += 1
        case "--no-cache":
            cfg.useCache = false
        case "--rebench":
            cfg.rebench = true
        case "--max-len" where i + 1 < args.count:
            cfg.maxLen = max(2, min(MAX_SEQ_LEN, Int(args[i + 1]) ?? 5)); i += 1
        case "--threads" where i + 1 < args.count:
            cfg.randomThreads = max(1024, Int(args[i + 1]) ?? 1_048_576); i += 1
        case "--gpu-tests" where i + 1 < args.count:
            cfg.gpuTests = max(64, Int(args[i + 1]) ?? 256); i += 1
        case "--cpu-tests" where i + 1 < args.count:
            cfg.cpuTests = max(1000, Int(args[i + 1]) ?? 10_000); i += 1
        case "--top-k" where i + 1 < args.count:
            cfg.topK = max(1, min(32, Int(args[i + 1]) ?? 16)); i += 1
        case "--bench-iters" where i + 1 < args.count:
            cfg.benchIters = max(100_000, Int(args[i + 1]) ?? 20_000_000); i += 1
        case "--seed" where i + 1 < args.count:
            cfg.seed = UInt32(args[i + 1]) ?? 0x2026_1221; i += 1
        case "--skip-z3":
            cfg.enableZ3 = false
        default:
            break
        }
        i += 1
    }
    return cfg
}

// 执行一次 Metal dispatch（共享统一内存，无额外拷贝）
func dispatchMetalPass(
    device: MTLDevice,
    queue: MTLCommandQueue,
    pipeline: MTLComputePipelineState,
    testsBuf: MTLBuffer,
    seedsBuf: MTLBuffer,
    outBuf: MTLBuffer,
    countBuf: MTLBuffer,
    params: SearchParams,
    threadCount: Int
) -> (elapsedMs: Double, totalHits: UInt32) {
    countBuf.contents().storeBytes(of: UInt32(0), as: UInt32.self)

    var p = params
    guard let paramsBuf = device.makeBuffer(bytes: &p, length: MemoryLayout<SearchParams>.stride, options: .storageModeShared),
          let cmdBuf = queue.makeCommandBuffer(),
          let encoder = cmdBuf.makeComputeCommandEncoder() else {
        fatalError("创建 Metal CommandBuffer / Encoder 失败")
    }

    encoder.setComputePipelineState(pipeline)
    encoder.setBuffer(testsBuf, offset: 0, index: 0)
    encoder.setBuffer(seedsBuf, offset: 0, index: 1)
    encoder.setBuffer(paramsBuf, offset: 0, index: 2)
    encoder.setBuffer(outBuf, offset: 0, index: 3)
    encoder.setBuffer(countBuf, offset: 0, index: 4)

    let tgWidth = min(pipeline.maxTotalThreadsPerThreadgroup, 256)
    let threadsPerGrid = MTLSize(width: threadCount, height: 1, depth: 1)
    let threadsPerGroup = MTLSize(width: tgWidth, height: 1, depth: 1)

    let t0 = DispatchTime.now().uptimeNanoseconds
    encoder.dispatchThreads(threadsPerGrid, threadsPerThreadgroup: threadsPerGroup)
    encoder.endEncoding()
    cmdBuf.commit()
    cmdBuf.waitUntilCompleted()
    let t1 = DispatchTime.now().uptimeNanoseconds

    let hits = countBuf.contents().load(as: UInt32.self)
    return (Double(t1 - t0) / 1e6, hits)
}

private func pad(_ s: String, _ width: Int, right: Bool = false) -> String {
    if s.count >= width { return s }
    let sp = String(repeating: " ", count: width - s.count)
    return right ? sp + s : s + sp
}

private struct BenchmarkSummary {
    let winner: CachedBenchmarkRecord?
    let updatedCandidates: [CachedCandidateRecord]
    let baselineNsPerOp: Double?
}

private func runBenchmarkAndPrint(
    target: TargetSpec,
    verified: [VerifiedCandidate],
    cfg: Config
) -> BenchmarkSummary {
    print("[Stage 3] \(cfg.cpuProfile) ARM64 原生微基准门禁（每项 \(cfg.benchIters) 次串行依赖链 × \(cfg.benchRounds) 轮取中位数）")
    if let note = target.cRefNote {
        print("  参考说明 : \(note)")
    }
    let rows = runArm64Microbenchmark(
        target: target,
        candidates: verified,
        iterations: cfg.benchIters,
        rounds: cfg.benchRounds
    )
    guard !rows.isEmpty else {
        print("微基准运行失败。")
        let fallback = verified.map { vc in
            CachedCandidateRecord(
                rawInsns: vc.candidate.canonicalKey,
                disasm: vc.candidate.disasmSingleLine,
                status: vc.status.rawValue,
                canonicalHash: vc.canonicalHash,
                insnCount: Int(vc.candidate.len),
                nsPerOp: nil,
                speedupVsBaseline: nil
            )
        }
        return BenchmarkSummary(winner: nil, updatedCandidates: fallback, baselineNsPerOp: nil)
    }

    let baseRow = rows.first { $0.isBaseline }
    let baseChecksum = baseRow?.checksum ?? 0
    let baseNs = baseRow?.nsPerOp

    print("")
    print("\(pad("名称", 28)) \(pad("指令", 4, right: true)) \(pad("中位数(ms)", 10, right: true)) \(pad("ns/op", 10, right: true)) \(pad("加速比", 8, right: true))  反汇编")
    print(String(repeating: "-", count: 108))

    var shorterButSlowerFlags: [String: String] = [:]
    let comparableRows = rows.filter { !$0.isHwRef }
    for a in comparableRows {
        for b in comparableRows {
            if a.insnCount < b.insnCount && a.nsPerOp > b.nsPerOp * 1.02 {
                let pct = ((a.nsPerOp / b.nsPerOp) - 1.0) * 100.0
                shorterButSlowerFlags[a.label] = "⚠️ 更短但更慢（比 \(b.label)[\(b.insnCount)条] 慢 \(String(format: "%.1f", pct))%）"
                break
            }
        }
    }

    var rowByCandIdx: [Int: BenchRow] = [:]
    for r in rows {
        if let ci = r.candIndex {
            rowByCandIdx[ci] = r
        }
        let csWarn = (r.checksum != baseChecksum) ? " [CHECKSUM不匹配!]" : ""
        let flag = shorterButSlowerFlags[r.label].map { "  \($0)" } ?? ""
        let line = "\(pad(r.label, 28)) \(pad("\(r.insnCount)", 4, right: true)) \(pad(String(format: "%.2f", r.medianMs), 10, right: true)) \(pad(String(format: "%.4f", r.nsPerOp), 10, right: true)) \(pad(String(format: "%.3fx", r.speedupVsBaseline), 8, right: true))  \(r.disasm)\(csWarn)\(flag)"
        print(line)
    }

    let updatedCandidates = verified.enumerated().map { idx, vc -> CachedCandidateRecord in
        let br = rowByCandIdx[idx]
        return CachedCandidateRecord(
            rawInsns: vc.candidate.canonicalKey,
            disasm: vc.candidate.disasmSingleLine,
            status: vc.status.rawValue,
            canonicalHash: vc.canonicalHash,
            insnCount: br?.insnCount ?? Int(vc.candidate.len),
            nsPerOp: br?.nsPerOp,
            speedupVsBaseline: br?.speedupVsBaseline
        )
    }

    print("")
    let candRows = rows.filter { !$0.isBaseline && !$0.isHwRef }
    var winnerRecord: CachedBenchmarkRecord? = nil
    if let best = candRows.min(by: { $0.nsPerOp < $1.nsPerOp }) {
        print("门禁裁决：最优幸存候选 = \(best.label) (\(best.insnCount) 条 ARM64 指令, \(String(format: "%.4f", best.nsPerOp)) ns/op, 相对基线 \(String(format: "%.3f", best.speedupVsBaseline))x)")
        print("          序列：\(best.disasm)")
        winnerRecord = CachedBenchmarkRecord(
            label: best.label,
            insnCount: best.insnCount,
            disasm: best.disasm,
            medianMs: best.medianMs,
            nsPerOp: best.nsPerOp,
            baselineNsPerOp: baseNs,
            speedupVsBaseline: best.speedupVsBaseline,
            shorterButSlowerCount: shorterButSlowerFlags.count
        )
    }
    if !shorterButSlowerFlags.isEmpty {
        print("实测反例：共标记 \(shorterButSlowerFlags.count) 条「指令更短但 \(cfg.cpuProfile) 实测更慢」的候选（印证指令数不能替代硬件微基准门禁）。")
    }
    return BenchmarkSummary(winner: winnerRecord, updatedCandidates: updatedCandidates, baselineNsPerOp: baseNs)
}

// 仅导出同时满足 Z3 unsat 且加速比 >= minExportSpeedup 的 peephole 规则
private func exportRuleIfQualified(
    exportPath: String,
    target: TargetSpec,
    taskKey: String,
    cpuProfile: String,
    candidates: [CachedCandidateRecord],
    baselineNsPerOp: Double?,
    minSpeedup: Double
) {
    let qualified = candidates.filter { rec in
        rec.status == VerificationStatus.z3Proven.rawValue && (rec.speedupVsBaseline ?? 0.0) >= minSpeedup
    }

    var table = PeepholeRuleTable.load(from: exportPath)
    table.minSpeedupThreshold = minSpeedup
    table.updatedAt = isoTimestampNow()

    guard let best = qualified.max(by: { ($0.speedupVsBaseline ?? 0) < ($1.speedupVsBaseline ?? 0) }),
          let repNs = best.nsPerOp,
          let speedup = best.speedupVsBaseline,
          let baseNs = baselineNsPerOp else {
        table.save(to: exportPath)
        print("[Export Rules] 未导出规则：无候选同时满足 Z3 unsat 且加速比 >= \(String(format: "%.2f", minSpeedup))x（已保留/写入空表：\(exportPath)）")
        return
    }

    let rKey = PeepholeRuleTable.ruleKey(taskKey: taskKey, cpuProfile: cpuProfile)
    table.rules[rKey] = PeepholeRuleEntry(
        taskKey: taskKey,
        taskName: target.name,
        cpuProfile: cpuProfile,
        smtExpr: target.smtExpr,
        originalSeq: target.baselineDisasm ?? target.baselineName,
        originalInsnCount: target.baselineInsnCount,
        replacementSeq: best.disasm,
        replacementInsnCount: best.insnCount ?? best.rawInsns.count,
        replacementRawInsns: best.rawInsns,
        baselineNsPerOp: baseNs,
        replacementNsPerOp: repNs,
        speedupVsBaseline: speedup,
        verificationStatus: best.status,
        canonicalHash: best.canonicalHash,
        exportedAt: isoTimestampNow()
    )
    table.save(to: exportPath)
    print("[Export Rules] 已导出 peephole 规则：\(exportPath) (key=\(rKey), speedup=\(String(format: "%.3f", speedup))x, \(best.disasm))")
}

func run() {
    var cfg = parseArgs()

    if let dumpPath = cfg.dumpSampleTaskPath {
        do {
            try writeSampleTaskJSON(to: dumpPath)
            print("已生成 SuperoptTask 示例 JSON：\(dumpPath)")
        } catch {
            fputs("生成示例 JSON 失败：\(error)\n", stderr)
            exit(1)
        }
        return
    }

    let target: TargetSpec
    var taskFrequency: Int? = nil
    var loadedVecCount: Int? = nil
    if let path = cfg.taskPath {
        do {
            let loaded = try loadTaskFromJSON(path: path)
            target = loaded.target
            if let ml = loaded.suggestedMaxLen {
                cfg.maxLen = max(2, min(MAX_SEQ_LEN, ml))
            }
            taskFrequency = loaded.frequency
            loadedVecCount = loaded.testVectorCount
        } catch {
            fputs("加载外部任务 JSON 失败（\(path)）：\(error)\n", stderr)
            exit(1)
        }
    } else {
        target = resolveTarget(name: cfg.targetName)
    }

    let taskKey = makeTaskCanonicalKey(target: target)
    let cacheLookupKey = HarukaCacheStore.cacheKey(cpuProfile: cfg.cpuProfile, taskKey: taskKey)
    var cacheStore = HarukaCacheStore.load(from: cfg.cachePath)

    print("=================================================================")
    print("  Haruka GPU-Assisted Superoptimizer (pair of Shio · Metal)")
    print("=================================================================")
    print("目标函数 : \(target.name) — \(target.description)")
    print("规范键   : \(taskKey) (cpu=\(cfg.cpuProfile))")
    if let freq = taskFrequency {
        print("采样热度 : \(freq) 次（Harvested Task）")
    }
    if let vc = loadedVecCount {
        print("测试向量 : \(vc) 组（外部 JSON 提供）")
    }
    print("ISA 上限 : max_len = \(cfg.maxLen), regs = r0..r3, 64-bit bitvector + cmp_lt/cneg/csel")
    print("随机种子 : 0x\(String(cfg.seed, radix: 16))")
    print("")

    // Souper 风格持久化缓存命中：跳过 GPU 海选与 Z3 重复证明
    if cfg.useCache, let hit = cacheStore.entries[cacheLookupKey] {
        print("[Cache HIT] 命中持久化缓存：\(cfg.cachePath) (key=\(cacheLookupKey), updated=\(hit.updatedAt))")
        print("  已证明候选 : \(hit.candidates.count) 条（跳过 Stage 1 Metal 海选与 Stage 2 Z3 重证）")
        for (idx, rec) in hit.candidates.enumerated() {
            print("  #\(idx) [hash=\(rec.canonicalHash.prefix(8))] \(rec.disasm)  | \(rec.status)")
        }
        if cfg.rebench {
            print("")
            let restored = hit.candidates.map { rec in
                let insns = rec.rawInsns.map { decodeInsn($0) }
                let st = VerificationStatus(rawValue: rec.status) ?? .z3Proven
                return VerifiedCandidate(candidate: makeCandidate(insns), status: st, passedTests: 0, canonicalHash: rec.canonicalHash)
            }
            let summary = runBenchmarkAndPrint(target: target, verified: restored, cfg: cfg)
            let updated = HarukaCacheEntry(
                taskKey: hit.taskKey,
                taskName: hit.taskName,
                cpuProfile: hit.cpuProfile,
                smtExpr: hit.smtExpr,
                baselineDisasm: target.baselineDisasm ?? hit.baselineDisasm,
                baselineInsnCount: target.baselineInsnCount ?? hit.baselineInsnCount,
                updatedAt: isoTimestampNow(),
                candidates: summary.updatedCandidates,
                winner: summary.winner
            )
            cacheStore.entries[cacheLookupKey] = updated
            cacheStore.save(to: cfg.cachePath)
            if let expPath = cfg.exportRulesPath {
                exportRuleIfQualified(
                    exportPath: expPath,
                    target: target,
                    taskKey: taskKey,
                    cpuProfile: cfg.cpuProfile,
                    candidates: summary.updatedCandidates,
                    baselineNsPerOp: summary.baselineNsPerOp,
                    minSpeedup: cfg.minExportSpeedup
                )
            }
        } else {
            if let w = hit.winner {
                print("")
                print("缓存最优裁决：\(w.label) (\(w.insnCount) 条 ARM64 指令, \(String(format: "%.4f", w.nsPerOp)) ns/op, 相对基线 \(String(format: "%.3f", w.speedupVsBaseline))x)")
                print("              序列：\(w.disasm)")
                if w.shorterButSlowerCount > 0 {
                    print("              历史反例：标记过 \(w.shorterButSlowerCount) 条「更短但更慢」候选")
                }
                print("              （如需重新实测微基准，请追加 --rebench）")
            }
            if let expPath = cfg.exportRulesPath {
                exportRuleIfQualified(
                    exportPath: expPath,
                    target: target,
                    taskKey: taskKey,
                    cpuProfile: cfg.cpuProfile,
                    candidates: hit.candidates,
                    baselineNsPerOp: hit.winner?.baselineNsPerOp,
                    minSpeedup: cfg.minExportSpeedup
                )
            }
        }
        return
    }

    // 初始化 Metal 设备与运行时编译 MSL shader
    guard let device = MTLCreateSystemDefaultDevice(),
          let queue = device.makeCommandQueue() else {
        fatalError("未检测到可用 Metal GPU 设备")
    }
    print("[Stage 1] Metal GPU 并行海选")
    print("  设备     : \(device.name) (Unified Memory / StorageModeShared)")

    let shaderPath = "Shaders/SuperoptKernel.metal"
    let shaderSource: String
    do {
        shaderSource = try String(contentsOfFile: shaderPath, encoding: .utf8)
    } catch {
        fatalError("读取 Metal shader 失败：\(shaderPath) (\(error))")
    }

    let library: MTLLibrary
    do {
        library = try device.makeLibrary(source: shaderSource, options: nil)
    } catch {
        fatalError("编译 Metal shader 失败：\(error)")
    }
    guard let kernelFn = library.makeFunction(name: "search_candidates") else {
        fatalError("未找到 kernel 函数 search_candidates")
    }
    let pipeline = try! device.makeComputePipelineState(function: kernelFn)

    let gpuTestSuite = buildTestSuite(target: target, count: cfg.gpuTests, seed: UInt64(cfg.seed))
    let maxOutputs = 4096

    guard let testsBuf = device.makeBuffer(
        bytes: gpuTestSuite,
        length: gpuTestSuite.count * MemoryLayout<TestVector>.stride,
        options: .storageModeShared
    ) else { fatalError("分配 testsBuf 失败") }

    let seedData = target.seedPool.isEmpty ? [Candidate()] : target.seedPool
    guard let seedsBuf = device.makeBuffer(
        bytes: seedData,
        length: seedData.count * MemoryLayout<Candidate>.stride,
        options: .storageModeShared
    ) else { fatalError("分配 seedsBuf 失败") }

    guard let outBuf = device.makeBuffer(
        length: maxOutputs * MemoryLayout<Candidate>.stride,
        options: .storageModeShared
    ), let countBuf = device.makeBuffer(
        length: MemoryLayout<UInt32>.stride,
        options: .storageModeShared
    ) else { fatalError("分配输出共享缓冲失败") }

    var collected: [Candidate] = []

    let pRandom = SearchParams(
        maxLen: UInt32(cfg.maxLen),
        numTests: UInt32(gpuTestSuite.count),
        maxOutputs: UInt32(maxOutputs),
        baseSeed: cfg.seed,
        mode: 0,
        numSeeds: UInt32(target.seedPool.count),
        numInputs: UInt32(target.numInputs)
    )
    let r1 = dispatchMetalPass(
        device: device, queue: queue, pipeline: pipeline,
        testsBuf: testsBuf, seedsBuf: seedsBuf, outBuf: outBuf, countBuf: countBuf,
        params: pRandom, threadCount: cfg.randomThreads
    )
    let n1 = Int(min(r1.totalHits, UInt32(maxOutputs)))
    let outPtr = outBuf.contents().bindMemory(to: Candidate.self, capacity: maxOutputs)
    for i in 0..<n1 { collected.append(outPtr[i]) }
    print("  Pass 1 (随机+变异) : \(cfg.randomThreads) 线程, 耗时 \(String(format: "%.2f", r1.elapsedMs)) ms, 命中 \(r1.totalHits) 条")

    // Pass 2: 通用 2-op 条件指令骨架 + (abs_i64) 3/4-op 位运算骨架
    if cfg.maxLen >= 2 {
        let enumCount = target.name.hasPrefix("abs_i64") ? (cfg.enumThreads + 4096) : 4096
        let pEnum = SearchParams(
            maxLen: UInt32(cfg.maxLen),
            numTests: UInt32(gpuTestSuite.count),
            maxOutputs: UInt32(maxOutputs),
            baseSeed: cfg.seed &+ 1,
            mode: 1,
            numSeeds: 0,
            numInputs: UInt32(target.numInputs)
        )
        let r2 = dispatchMetalPass(
            device: device, queue: queue, pipeline: pipeline,
            testsBuf: testsBuf, seedsBuf: seedsBuf, outBuf: outBuf, countBuf: countBuf,
            params: pEnum, threadCount: enumCount
        )
        let n2 = Int(min(r2.totalHits, UInt32(maxOutputs)))
        for i in 0..<n2 { collected.append(outPtr[i]) }
        print("  Pass 2 (结构化枚举): \(enumCount) 线程, 耗时 \(String(format: "%.2f", r2.elapsedMs)) ms, 命中 \(r2.totalHits) 条")
    }
    print("  GPU 汇总候选       : \(collected.count) 条（已通过 \(gpuTestSuite.count) 组边界+随机测试）\n")

    // Stage 2: Souper 风格 DCE + 复写传播 + 幂等折叠 + 规范化去重 + Z3 形式化验证
    print("[Stage 2] Souper 规范化 / DCE 与 CPU 二次复核")
    let ver = verifyCandidatesOnCPU(
        rawCandidates: collected,
        target: target,
        topK: cfg.topK,
        numTests: cfg.cpuTests,
        enableZ3: cfg.enableZ3
    )
    if let z3 = ver.z3Path {
        print("  验证模式 : \(z3) (SMT-LIB2 QF_BV 形式化验证已启用) + \(cfg.cpuTests) 组测试")
    } else {
        print("  验证模式 : 高覆盖随机 + 边界验证（未检测到 z3 或无 SMT，\(cfg.cpuTests) 组测试）")
    }
    print("  DCE 清理 : \(ver.deadOpsRemoved) 条死指令 | 规范去重 : \(ver.duplicates) 条 | 过滤假阳性 : \(ver.falsePositives) 条 | 幸存 Top-K : \(ver.verified.count) 条\n")

    guard !ver.verified.isEmpty else {
        print("未找到通过复核的候选序列。可尝试增大 --threads 或 --max-len。")
        return
    }

    for (idx, vc) in ver.verified.enumerated() {
        print("  #\(idx) [len=\(vc.candidate.len), hash=\(vc.canonicalHash.prefix(8))] \(vc.candidate.disasmSingleLine)  | \(vc.status.rawValue)")
    }
    print("")

    let summary = runBenchmarkAndPrint(target: target, verified: ver.verified, cfg: cfg)

    // 写入持久化缓存
    if cfg.useCache {
        cacheStore.entries[cacheLookupKey] = HarukaCacheEntry(
            taskKey: taskKey,
            taskName: target.name,
            cpuProfile: cfg.cpuProfile,
            smtExpr: target.smtExpr,
            baselineDisasm: target.baselineDisasm,
            baselineInsnCount: target.baselineInsnCount,
            updatedAt: isoTimestampNow(),
            candidates: summary.updatedCandidates,
            winner: summary.winner
        )
        cacheStore.save(to: cfg.cachePath)
        print("\n[Cache SAVED] 已写入缓存：\(cfg.cachePath) (key=\(cacheLookupKey))")
    }

    // 可选导出规则表 JSON
    if let expPath = cfg.exportRulesPath {
        exportRuleIfQualified(
            exportPath: expPath,
            target: target,
            taskKey: taskKey,
            cpuProfile: cfg.cpuProfile,
            candidates: summary.updatedCandidates,
            baselineNsPerOp: summary.baselineNsPerOp,
            minSpeedup: cfg.minExportSpeedup
        )
    }
}

run()
