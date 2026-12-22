"""Verify public V2 trace commands from independently assembled V1 and V2 images."""
import argparse
from collections import Counter
import hashlib
import importlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from checks.verify import capture
from format.verify import checksum
from geometry.verify import HEADER_BYTES, signed
from harness import ROOT

protocol = importlib.import_module('class-checks.verify')
E = protocol.E
MODES = ('inspect', 'stats', 'gc', 'scheduler', 'check')
CLASSES = ('critical', 'alloc', 'lock', 'wait', 'gpu')
METRICS = ('capacity','events','dropped','filtered','missing','invalid','metadata_invalid','first_tick','last_tick')
NAMES = ('', 'PROCESS_START', 'PROCESS_END', 'GC_START', 'GC_END', 'GC_MARK_START', 'GC_MARK_END',
         'GC_SWEEP_START', 'GC_SWEEP_END', 'SAFEPOINT_REQUEST', 'SAFEPOINT_ENTER', 'SAFEPOINT_EXIT',
         'ALLOC', 'ALLOC_FAILURE', 'ALLOCATOR_RECLAIM', 'EPOCH_ENTER', 'EPOCH_EXIT', 'THREAD_CREATE', 'THREAD_EXIT',
         'THREAD_PARK', 'THREAD_UNPARK', 'WAIT', 'WAKE', 'ALLOCATOR_EXPAND', 'LOCK_ACQUIRE', 'LOCK_RELEASE', 'OUT_OF_MEMORY')
V2_NAMES = (*NAMES, 'GPU_KERNEL', 'GPU_COPY_H2D', 'GPU_COPY_D2H', 'GPU_COPY_D2D', 'GPU_COPY_PEER',
            'GPU_EVENT_RECORD', 'GPU_EVENT_WAIT', 'GPU_CPU_SYNC')
GC_LIST = {3,4,5,6,7,8,9,10,11,14,15,16,23,26}
SCHED_LIST = {17,18,19,20,21,22,24,25}


def detail_image(main, worker=(), *, seal=True, caps=(16,2,4,4,2)):
    programs = [[E(x) if isinstance(x, int) else x for x in events] for events in (main, worker)]
    data, stats, events = protocol.stream(*programs, seal=seal, caps=caps)
    records = []
    for slot, program in enumerate(programs):
        seq = [0] * len(caps)
        cycle = 0
        for p, e in enumerate(program, 1):
            if e.kind == 3:
                cycle = p
            if e.filtered:
                continue
            kind = e.kind
            c = 1 if kind == 12 else 2 if kind in (24,25) else 3 if kind in (21,22) else 4 if 27 <= kind <= 34 else 0
            seq[c] += 1
            start = HEADER_BYTES + slot*(64*(1 + len(caps)) + 80*sum(caps)) + 64 + c*64 + 80*sum(caps[:c])
            offset = start + 64 + ((seq[c]-1) % caps[c])*80
            tick = p*10 if e.tick < 0 else e.tick
            context = cycle if kind in protocol.PHASES and not e.context else e.context
            value = 1 if kind == 3 else (7+p if kind in (12,21,22,24,25) else 0)
            detail = p+100 if kind in (12,21,22,24,25) else 0
            site = 900+100*slot+p
            actor = slot if e.actor < 0 else e.actor
            ordinal = e.ordinal or p
            body = struct.pack('<9Q',seq[c],tick,actor,kind,value,context,detail,ordinal,site)
            data[offset:offset+80] = body + struct.pack('<Q',checksum(body) ^ int(e.bad))
            records.append((slot, c, seq[c], ordinal, tick, actor, kind, value, context, detail, site, e.bad))
        records = [r for r in records if r[0] != slot or r[2] > seq[r[1]]-caps[r[1]]]
    records = [r for r in records if not r[-1]]
    occurrences = Counter((r[0], r[3]) for r in records)
    records = sorted((r for r in records if occurrences[r[0],r[3]] == 1), key=lambda r:(r[0],r[3]))
    if len(records) != events:
        raise ValueError('inconsistent fixture history')
    return data, stats, records


def listing(row, confirmed=False):
    slot, c, seq, p, tick, actor, kind, value, context, detail, site, _ = row
    name = 'confirmed_transition' if confirmed else V2_NAMES[kind]
    fields = f'{name} stream={slot} thread={actor} class={CLASSES[c]} class_seq={seq} producer_seq={p} ticks={tick}'
    if confirmed:
        fields += f' kind={kind}'
    return fields + f' value={value} context={context} detail={detail} site_id={site}'


def text(lines):
    return ('\n'.join(lines)+'\n').encode()


def v2_cases(locales):
    # Workers use an earlier tick interval, including equal ticks. Per-slot
    # listings still put the main stream first and retain producer order.
    main = [1,E(9,1),E(15,1),3,5,6,7,8,4,E(16,1),21,12,27,2]
    worker = [17,E(10,1),E(11,1),21,22,24,25,18]
    main = [(E(x) if isinstance(x,int) else x)._replace(tick=1000+7*i) for i,x in enumerate(main)]
    worker = [(E(x) if isinstance(x,int) else x)._replace(tick=2+i//2) for i,x in enumerate(worker)]
    for case, main_rows, workers, seal, status, history, bad, ticks, violations, epochs, insufficient in [
        ('mixed',main,worker,True,'complete','intact',0,35,[],[],0),
        ('lossy',[1,12,12,12,12,E(12,filtered=True),2],[],True,'complete','lossy',0,0,[],[],1),
        ('open',[1,21],[],False,'incomplete','partial',0,0,[],[],1),
        ('corrupt',[1,E(12,bad=True),2],[],True,'corrupt','partial',1,0,[],[],1),
        ('open-corrupt',[1,E(12,bad=True)],[],False,'corrupt','partial',1,0,[],[],1),
        ('confirmed-only',[1,24,24,25,2],[],True,'complete','intact',0,0,[(0,3)],[],0),
        ('missing-request',[1,2],[17,E(10,1),E(11,1),18],True,'complete','intact',0,0,[],[1],0),
    ]:
        data, stats, records = detail_image(main_rows, workers, seal=seal)
        producers = 129 if workers else 1
        counts = Counter(r[6] for r in records)
        dropped = sum(c[3] for c in stats)
        filtered = sum(c[4] for c in stats)
        fields = dict(status=status,format_version=2,runtime='2.2.0-dev',build='pure Mio Native AOT',platform='darwin-arm64',
                      flags=3,gc_stress=1,gc_observe=1,rings=producers,ring_classes=len(CLASSES),record_bytes=80,
                      producer_stride=(len(data)-HEADER_BYTES)//producers,file_bytes=len(data),budget_bytes=1<<24,tick_hz=24000000,
                      events=len(records),dropped=dropped,filtered=filtered,history=history,missing_records=0,
                      invalid_records_or_metadata=bad,gc_ticks=ticks)
        for class_name, values in zip(CLASSES, stats):
            fields.update((f'class.{class_name}.{k}', v) for k, v in zip(METRICS, values[1:]))
        for lang in ('en-US', 'zh-CN') if case == 'mixed' else ('en-US',):
            for verb in MODES:
                lines = []
                extra = {}
                if verb in ('gc','scheduler'):
                    kinds = GC_LIST if verb == 'gc' else SCHED_LIST
                    lines = [listing(r) for r in records if r[6] in kinds]
                if verb == 'stats':
                    extra.update((V2_NAMES[i], counts[i]) for i in range(1,len(V2_NAMES)))
                if verb == 'check':
                    lines = [listing(r, True) for r in records if (r[0],r[3]) in violations]
                    lines.extend(f'invalid_safepoint_epoch={v}' for v in epochs)
                    extra.update(confirmed=len(violations)+len(epochs),possible=0,insufficient=insufficient,coverage=locales[lang]['trace.coverage'])
                lines.extend(f'{k}={v}' for k,v in fields.items())
                lines.extend(f'{k}={v}' for k,v in extra.items())
                code = int(status != 'complete' or (verb == 'check' and bool(violations or epochs)))
                yield case, lang, verb, data, code, text(lines)


def v1_cases(locales):
    data = capture([1,2])
    fields = dict(status='complete',format_version=1,runtime='2.2.0-dev',build='pure Mio Native AOT',platform='darwin-arm64',
                  gc_stress=0,gc_observe=0,rings=1,ring_capacity=512,tick_hz=24000000,events=2,dropped=0,
                  history='intact',missing_records=0,invalid_records_or_metadata=0,gc_ticks=0)
    for verb in MODES:
        summary = fields.copy()
        if verb == 'stats':
            summary.update((NAMES[i], int(i in (1,2))) for i in range(1,len(NAMES)))
        if verb == 'check':
            summary.update(confirmed=0,possible=0,insufficient=0,coverage=locales['en-US']['trace.coverage'])
        yield 'v1', 'en-US', verb, data, 0, text([f'{k}={v}' for k,v in summary.items()])


def errors(locales):
    good, *_ = detail_image([1,2])
    version = bytearray(good); struct.pack_into('<Q',version,8,3)
    mandatory = bytearray(good); struct.pack_into('<Q',mandatory,128,1)
    for case, data, key, status in [
        ('header-short',good[:HEADER_BYTES-1],'trace.truncated_header','incomplete'), ('records-short',good[:-1],'trace.read_records','incomplete'),
        ('extra',good+b'X','trace.trailing_bytes','corrupt'), ('major',signed(version[:HEADER_BYTES])+version[HEADER_BYTES:],'trace.unknown_version',''),
        ('required',signed(mandatory[:HEADER_BYTES])+mandatory[HEADER_BYTES:],'trace.invalid_header','corrupt')]:
        for lang,tr in locales.items():
            lines = [f'status={status}'] if status else []
            lines.append('E_TRACE '+tr[key]); yield case,lang,'inspect',data,1,text(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mio',type=Path,required=True)
    mio = parser.parse_args().mio.resolve()
    locales = {lang:json.loads((ROOT/f'selfhost/i18n/locales/{lang}.json').read_text())['messages'] for lang in ('en-US','zh-CN')}
    env = {**os.environ, 'NO_COLOR':'1', 'COLUMNS':'100'}
    corpus, output = hashlib.sha256(),hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix='mio-v2-cli-') as tmp:
        work = Path(tmp); path = work/'sample.mttd'
        vectors = [*v1_cases(locales), *v2_cases(locales), *errors(locales)]
        for label,lang,verb,data,code,wanted in vectors:
            path.write_bytes(data)
            result = subprocess.run([mio,'--color=never','--lang='+lang,'trace',verb,path.name],cwd=work,env=env,capture_output=True,timeout=12)
            if result.returncode != code or result.stderr or result.stdout != wanted:
                raise ValueError(f'{label}/{lang}/{verb}: exit={result.returncode}, stderr={result.stderr!r}, stdout={result.stdout!r}, wanted={wanted!r}')
            key = f'{label}\0{lang}\0{verb}\0'.encode()
            corpus.update(key+struct.pack('<I',len(data))+data)
            output.update(key+bytes([code])+result.stdout)
    print(f'cases={len(vectors)} corpus_sha256={corpus.hexdigest()} output_sha256={output.hexdigest()}')


if __name__ == '__main__':
    main()
