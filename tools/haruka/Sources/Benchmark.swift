import Foundation

struct BenchRow {
    let label: String
    let isBaseline: Bool
    let isHwRef: Bool
    let candIndex: Int?
    let insnCount: Int
    let disasm: String
    let medianMs: Double
    let nsPerOp: Double
    let speedupVsBaseline: Double
    let checksum: UInt64
}

// 将单条虚拟 ISA 指令翻译为真实 ARM64 内联汇编指令（r0..r3 -> x0..x3, x4 为临时常量寄存器）
private func emitArm64Insn(_ d: DecodedInsn) -> [String] {
    let dst = "x\(d.dst)"
    let s1 = "x\(d.src1)"

    func loadImmToX4(_ v: Int64) -> [String] {
        if v >= 0 {
            return ["mov x4, #\(v)"]
        } else if v == -1 {
            return ["movn x4, #0"]
        } else {
            return ["mov x4, #\(UInt64(bitPattern: v))"]
        }
    }

    switch d.op {
    case .nop:
        return []
    case .mov:
        if d.dst == d.src1 { return [] }
        return ["mov \(dst), \(s1)"]
    case .neg:
        return ["neg \(dst), \(s1)"]
    case .not:
        return ["mvn \(dst), \(s1)"]
    case .add:
        if d.useImm {
            let v = d.immValue
            if v == 0 { return d.dst == d.src1 ? [] : ["mov \(dst), \(s1)"] }
            if v > 0 && v < 4096 { return ["add \(dst), \(s1), #\(v)"] }
            if v < 0 && (-v) < 4096 { return ["sub \(dst), \(s1), #\(-v)"] }
            return loadImmToX4(v) + ["add \(dst), \(s1), x4"]
        }
        return ["add \(dst), \(s1), x\(d.rhs & 3)"]
    case .sub:
        if d.useImm {
            let v = d.immValue
            if v == 0 { return d.dst == d.src1 ? [] : ["mov \(dst), \(s1)"] }
            if v > 0 && v < 4096 { return ["sub \(dst), \(s1), #\(v)"] }
            if v < 0 && (-v) < 4096 { return ["add \(dst), \(s1), #\(-v)"] }
            return loadImmToX4(v) + ["sub \(dst), \(s1), x4"]
        }
        return ["sub \(dst), \(s1), x\(d.rhs & 3)"]
    case .mul:
        if d.useImm {
            return loadImmToX4(d.immValue) + ["mul \(dst), \(s1), x4"]
        }
        return ["mul \(dst), \(s1), x\(d.rhs & 3)"]
    case .shl:
        if d.useImm {
            let sh = UInt64(bitPattern: d.immValue) & 63
            if sh == 0 { return d.dst == d.src1 ? [] : ["mov \(dst), \(s1)"] }
            return ["lsl \(dst), \(s1), #\(sh)"]
        }
        return ["lsl \(dst), \(s1), x\(d.rhs & 3)"]
    case .shr:
        if d.useImm {
            let sh = UInt64(bitPattern: d.immValue) & 63
            if sh == 0 { return d.dst == d.src1 ? [] : ["mov \(dst), \(s1)"] }
            return ["lsr \(dst), \(s1), #\(sh)"]
        }
        return ["lsr \(dst), \(s1), x\(d.rhs & 3)"]
    case .sar:
        if d.useImm {
            let sh = UInt64(bitPattern: d.immValue) & 63
            if sh == 0 { return d.dst == d.src1 ? [] : ["mov \(dst), \(s1)"] }
            return ["asr \(dst), \(s1), #\(sh)"]
        }
        return ["asr \(dst), \(s1), x\(d.rhs & 3)"]
    case .and:
        if d.useImm {
            return loadImmToX4(d.immValue) + ["and \(dst), \(s1), x4"]
        }
        return ["and \(dst), \(s1), x\(d.rhs & 3)"]
    case .or:
        if d.useImm {
            let v = d.immValue
            if v == 1 || v == 2 {
                return ["orr \(dst), \(s1), #\(v)"]
            }
            return loadImmToX4(v) + ["orr \(dst), \(s1), x4"]
        }
        return ["orr \(dst), \(s1), x\(d.rhs & 3)"]
    case .xor:
        if d.useImm {
            let v = d.immValue
            if v == 1 || v == 2 {
                return ["eor \(dst), \(s1), #\(v)"]
            }
            return loadImmToX4(v) + ["eor \(dst), \(s1), x4"]
        }
        return ["eor \(dst), \(s1), x\(d.rhs & 3)"]
    case .cmp_lt:
        if d.useImm {
            let v = d.immValue
            if v >= 0 && v < 4096 { return ["cmp \(s1), #\(v)"] }
            if v < 0 && (-v) < 4096 { return ["cmn \(s1), #\(-v)"] }
            return loadImmToX4(v) + ["cmp \(s1), x4"]
        }
        return ["cmp \(s1), x\(d.rhs & 3)"]
    case .cneg:
        return ["cneg \(dst), \(s1), lt"]
    case .csel:
        if d.useImm {
            let v = d.immValue
            if v == 0 { return ["csel \(dst), \(s1), xzr, lt"] }
            return loadImmToX4(v) + ["csel \(dst), \(s1), x4, lt"]
        }
        return ["csel \(dst), \(s1), x\(d.rhs & 3), lt"]
    }
}

// 检查候选是否在写入前读取了 r2/r3，若是则生成零初始化指令以保证语义一致
private func emitRegZeroInit(_ cand: Candidate) -> [String] {
    var written = 0b0011 // r0, r1 为输入
    var needZero = Set<Int>()
    for i in 0..<Int(cand.len) {
        let d = decodeInsn(cand.getInsn(i))
        if d.op == .nop { continue }
        if (written & (1 << d.src1)) == 0 { needZero.insert(d.src1) }
        if d.usesRhsOperand && !d.useImm {
            let r2 = d.rhs & 3
            if (written & (1 << r2)) == 0 { needZero.insert(r2) }
        }
        if d.writesGPR {
            written |= (1 << d.dst)
        }
    }
    return needZero.sorted().map { "mov x\($0), #0" }
}

// 生成单个候选的 ARM64 C + inline asm 测试函数
private func generateCandidateCFunc(index: Int, cand: Candidate) -> (code: String, armInsnCount: Int) {
    let asmLines = emitRegZeroInit(cand) + cand.instructionList.flatMap { emitArm64Insn($0) }
    let escapedAsm = asmLines.map { "        \"\($0)\\n\"" }.joined(separator: "\n")
    let code = """
    __attribute__((noinline))
    static uint64_t bench_cand_\(index)(uint64_t in0, uint64_t in1) {
        register uint64_t x0 __asm__("x0") = in0;
        register uint64_t x1 __asm__("x1") = in1;
        register uint64_t x2 __asm__("x2");
        register uint64_t x3 __asm__("x3");
        register uint64_t x4 __asm__("x4");
        __asm__ volatile(
    \(escapedAsm)
            : "+r"(x0), "+r"(x1), "=r"(x2), "=r"(x3), "=r"(x4)
            :
            : "cc"
        );
        return x0;
    }
    """
    return (code, asmLines.count)
}

// 生成并运行 Apple Silicon ARM64 原生微基准门禁
func runArm64Microbenchmark(
    target: TargetSpec,
    candidates: [VerifiedCandidate],
    iterations: Int = 20_000_000,
    rounds: Int = 7
) -> [BenchRow] {
    let tmpDir = URL(fileURLWithPath: "../../build/haruka/tmp/haruka_bench_\(getpid())").standardizedFileURL.path
    try? FileManager.default.createDirectory(atPath: tmpDir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(atPath: tmpDir) }

    let cPath = "\(tmpDir)/bench.c"
    let binPath = "\(tmpDir)/bench_bin"

    var funcDefs: [String] = []
    var entries: [(label: String, isBase: Bool, isHwRef: Bool, candIndex: Int?, insnCount: Int, disasm: String, fnName: String)] = []

    // 基线函数
    funcDefs.append(target.baselineCCode)
    funcDefs.append("""
    __attribute__((noinline))
    static uint64_t wrap_baseline(uint64_t x, uint64_t y) {
        return bench_baseline(x, y);
    }
    """)
    entries.append((
        label: target.baselineName,
        isBase: true,
        isHwRef: false,
        candIndex: nil,
        insnCount: target.baselineInsnCount ?? (target.name.hasPrefix("abs_i64") ? 3 : 2),
        disasm: target.baselineDisasm ?? (target.name.hasPrefix("abs_i64") ? "asr x2,x0,#63; eor x0,x0,x2; sub x0,x0,x2" : "baseline"),
        fnName: "wrap_baseline"
    ))

    // 如果是 abs_i64，额外加入 ARM64 硬件 cneg 参考对照（非候选）
    if target.name.hasPrefix("abs_i64") {
        funcDefs.append("""
        __attribute__((noinline))
        static uint64_t wrap_hw_cneg(uint64_t x, uint64_t y) {
            (void)y;
            uint64_t out;
            __asm__ volatile(
                "cmp %1, #0\\n"
                "cneg %0, %1, lt\\n"
                : "=r"(out)
                : "r"(x)
                : "cc"
            );
            return out;
        }
        """)
        entries.append((
            label: "hw_ref_cneg",
            isBase: false,
            isHwRef: true,
            candIndex: nil,
            insnCount: 2,
            disasm: "cmp x0, #0; cneg x0, x0, lt",
            fnName: "wrap_hw_cneg"
        ))
    }

    // 候选函数
    for (idx, vc) in candidates.enumerated() {
        let gen = generateCandidateCFunc(index: idx, cand: vc.candidate)
        funcDefs.append(gen.code)
        entries.append((
            label: "cand_\(idx)",
            isBase: false,
            isHwRef: false,
            candIndex: idx,
            insnCount: gen.armInsnCount,
            disasm: vc.candidate.disasmSingleLine,
            fnName: "bench_cand_\(idx)"
        ))
    }

    var runCalls = ""
    for e in entries {
        runCalls += """
            run_bench("\(e.label)", \(e.fnName), \(iterations), \(rounds));
        """
    }

    let cSource = """
    #include <stdint.h>
    #include <stdio.h>
    #include <stdlib.h>
    #include <time.h>

    static volatile uint64_t g_sink = 0;

    static double now_ns(void) {
        struct timespec ts;
        clock_gettime(CLOCK_MONOTONIC_RAW, &ts);
        return (double)ts.tv_sec * 1e9 + (double)ts.tv_nsec;
    }

    static int cmp_double(const void* a, const void* b) {
        double da = *(const double*)a;
        double db = *(const double*)b;
        return (da > db) - (da < db);
    }

    \(funcDefs.joined(separator: "\n\n"))

    typedef uint64_t (*bench_fn_t)(uint64_t, uint64_t);

    static void run_bench(const char* label, bench_fn_t fn, int iters, int rounds) {
        double times_ms[32];
        if (rounds > 32) rounds = 32;

        // 预热
        uint64_t warm = 0x123456789ABCDEF0ULL;
        for (int i = 0; i < 200000; ++i) {
            warm = fn(warm ^ (uint64_t)(i - 100000), 1ULL);
        }
        g_sink = warm;

        uint64_t last_acc = 0;
        for (int r = 0; r < rounds; ++r) {
            uint64_t acc = 0xFEDCBA9876543210ULL ^ (uint64_t)(r * 2654435761U);
            double t0 = now_ns();
            for (int i = 0; i < iters; ++i) {
                // 串行数据依赖链 + 正负交替输入 + 防 DCE 屏障
                uint64_t x = acc ^ (uint64_t)((i & 1) ? -i : i);
                acc = fn(x, 1ULL);
                __asm__ volatile("" : "+r"(acc) : : "memory");
            }
            double t1 = now_ns();
            times_ms[r] = (t1 - t0) / 1e6;
            last_acc ^= acc;
        }
        g_sink = last_acc;
        qsort(times_ms, (size_t)rounds, sizeof(double), cmp_double);
        double med_ms = times_ms[rounds / 2];
        double ns_per_op = (med_ms * 1e6) / (double)iters;
        printf("%s|%.4f|%.4f|%llu\\n", label, med_ms, ns_per_op, (unsigned long long)last_acc);
    }

    int main(void) {
    \(runCalls)
        return 0;
    }
    """

    do {
        try cSource.write(toFile: cPath, atomically: true, encoding: .utf8)

        let compile = Process()
        compile.executableURL = URL(fileURLWithPath: "/usr/bin/clang")
        compile.arguments = ["-O3", "-arch", "arm64", cPath, "-o", binPath]
        var env = ProcessInfo.processInfo.environment
        env["TMPDIR"] = tmpDir
        compile.environment = env
        let errPipe = Pipe()
        compile.standardError = errPipe
        try compile.run()
        compile.waitUntilExit()
        if compile.terminationStatus != 0 {
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            let errMsg = String(data: errData, encoding: .utf8) ?? ""
            fputs("ARM64 微基准编译失败：\n\(errMsg)\n", stderr)
            return []
        }

        let run = Process()
        run.executableURL = URL(fileURLWithPath: binPath)
        let outPipe = Pipe()
        run.standardOutput = outPipe
        try run.run()
        run.waitUntilExit()

        let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        let outStr = String(data: outData, encoding: .utf8) ?? ""
        let lines = outStr.split(separator: "\n")

        var rawMap: [String: (ms: Double, ns: Double, checksum: UInt64)] = [:]
        for line in lines {
            let parts = line.split(separator: "|")
            if parts.count == 4,
               let ms = Double(parts[1]),
               let ns = Double(parts[2]),
               let cs = UInt64(parts[3]) {
                rawMap[String(parts[0])] = (ms, ns, cs)
            }
        }

        let baseNs = rawMap[target.baselineName]?.ns ?? 1.0
        var rows: [BenchRow] = []
        for e in entries {
            guard let m = rawMap[e.label] else { continue }
            rows.append(BenchRow(
                label: e.label,
                isBaseline: e.isBase,
                isHwRef: e.isHwRef,
                candIndex: e.candIndex,
                insnCount: e.insnCount,
                disasm: e.disasm,
                medianMs: m.ms,
                nsPerOp: m.ns,
                speedupVsBaseline: baseNs / max(m.ns, 1e-9),
                checksum: m.checksum
            ))
        }
        return rows
    } catch {
        fputs("微基准执行异常：\(error)\n", stderr)
        return []
    }
}
