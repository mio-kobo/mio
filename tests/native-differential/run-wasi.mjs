import { spawnSync } from 'node:child_process';
import { mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { WASI } from 'node:wasi';

const script = fileURLToPath(import.meta.url);
const root = fileURLToPath(new URL('../..', import.meta.url));
const suite = join(root, 'tests', 'native-differential');
const cases = join(suite, 'cases');
const slowStress = new Set(['gc_garbage', 'gc_keeps_live_data']);

function runWasm(image) {
    const bytes = readFileSync(image);
    if (!WebAssembly.validate(bytes)) {
        // Module construction provides the validator's function index and offset.
        new WebAssembly.Module(bytes);
        throw new Error('WebAssembly validation failed');
    }
    const wasi = new WASI({ version: 'preview1', returnOnExit: true });
    const wasm = new WebAssembly.Instance(new WebAssembly.Module(bytes), wasi.getImportObject());
    try {
        return wasi.start(wasm);
    } catch (error) {
        if (!(error instanceof WebAssembly.RuntimeError)) throw error;
        console.error(error.message);
        return 1;
    }
}

function invoke(command, args, timeout = 180_000) {
    const result = spawnSync(command, args, { cwd: root, timeout });
    if (result.error) throw result.error;
    if (result.signal) throw new Error(`terminated by ${result.signal}`);
    return result;
}

function compareDiagnostic(build, source) {
    if (build.status !== 1) throw new Error(`expected rejected build, exit 1, got ${build.status}`);
    const expected = JSON.parse(readFileSync(source.replace(/\.mio$/, '.diagnostic'), 'utf8'));
    const diagnostic = JSON.parse(build.stderr.toString().split('\n')[0]);
    const { line, column } = diagnostic.labels.find(label => label.primary).span.start;
    const actual = [diagnostic.code, line, column];
    if (JSON.stringify(actual) !== JSON.stringify(expected)) {
        throw new Error(`expected diagnostic ${expected}, got ${actual}`);
    }
}

function runCase(compiler, source, image, stress, invalid) {
    const args = ['build', source, '--target=wasm32-wasi', '--bunko-root', join(root, 'bunko'), '-o', image];
    if (stress) args.push('--gc-stress');
    if (invalid) args.push('--format=json');
    const build = invoke(compiler, args);
    if (invalid) {
        compareDiagnostic(build, source);
        return;
    }
    if (build.status !== 0) {
        throw new Error(`build exited ${build.status}\n${build.stderr.toString().trim()}`);
    }
    const longStress = stress && slowStress.has(basename(source, '.mio'));
    const run = invoke(process.execPath, ['--no-warnings', script, '--run', image], longStress ? 1_800_000 : 180_000);
    if (run.status !== 0 && run.status !== 1) {
        throw new Error(`WASI runner exited ${run.status}\n${run.stderr.toString().trim()}`);
    }
    const expectedOut = readFileSync(source.replace(/\.mio$/, '.expected'));
    const expectedExit = readFileSync(source.replace(/\.mio$/, '.exit'), 'utf8').trim();
    const actualExit = run.status === 0 ? '0' : 'nonzero';
    if (actualExit !== expectedExit || !run.stdout.equals(expectedOut)) {
        throw new Error(`expected exit ${expectedExit}, got ${actualExit}\n`
            + `expected stdout ${JSON.stringify(expectedOut.toString())}\n`
            + `actual stdout   ${JSON.stringify(run.stdout.toString())}\n${run.stderr.toString().trim()}`);
    }
}

function runSuite(compiler, selections, includeSlowStress) {
    const compileErrors = join(cases, 'compile-errors');
    const sourceDirs = [cases, compileErrors, join(suite, 'wasi-cases')];
    const files = sourceDirs.flatMap(directory => readdirSync(directory).sort()
        .filter(name => name.endsWith('.mio'))
        .map(name => ({ name: name.slice(0, -4), source: join(directory, name), invalid: directory === compileErrors })));
    const selected = selections.length ? files.filter(({ name }) => selections.includes(name)) : files;
    if (selections.some(selection => !selected.some(({ name }) => name === selection))) {
        throw new Error('unknown case name');
    }
    const output = mkdtempSync(join(tmpdir(), 'mio-wasi-'));
    let failed = 0;
    try {
        for (const mode of ['normal', 'gc-stress']) {
            let passed = 0;
            let skipped = 0;
            for (const { name, source, invalid } of selected) {
                if (mode === 'gc-stress' && slowStress.has(name) && !includeSlowStress) {
                    console.log(`SKIP ${mode} ${name}`);
                    skipped++;
                    continue;
                }
                try {
                    runCase(compiler, source, join(output, `${name}.${mode}.wasm`), mode === 'gc-stress', invalid);
                    console.log(`PASS ${mode} ${name}`);
                    passed++;
                } catch (error) {
                    console.error(`FAIL ${mode} ${name} — ${error.message}`);
                }
            }
            const failures = selected.length - passed - skipped;
            failed += failures;
            console.log(`${mode} — ${passed}/${passed + failures} passed, ${skipped} skipped`);
        }
    } finally {
        rmSync(output, { recursive: true, force: true });
    }
    return failed === 0 ? 0 : 1;
}

const [command, ...args] = process.argv.slice(2);
try {
    if (command === '--run' && args.length === 1) {
        process.exitCode = runWasm(args[0]);
    } else if (command && command !== '--run') {
        const includeSlowStress = args.includes('--include-slow-stress');
        process.exitCode = runSuite(resolve(command), args.filter(arg => arg !== '--include-slow-stress'), includeSlowStress);
    } else {
        throw new Error('usage: node run-wasi.mjs MIO [--include-slow-stress] [CASE ...] | --run FILE.wasm');
    }
} catch (error) {
    console.error(error.message);
    process.exitCode = 2;
}
