"""Darwin native bootstrap commands, run from the source checkout."""
from pathlib import Path

PACKAGE = 'selfhost/bootstrap-stage'


def sandbox(root, seed, output):
    # Descendants use the checkout Bunko, an empty search path and no GH_TOKEN.
    return ['/usr/bin/env', '-u', 'GH_TOKEN', 'PATH=', 'MIO_BUNKO=' + str(root / 'bunko'), '/usr/bin/sandbox-exec',
            '-D', 'SEED=' + str(seed), '-D', 'SOURCE=' + str(root), '-D', 'OUT=' + str(output),
            '-f', root / 'tools/native-ci/production.sb']


def stages(root: Path, seed: Path, output: Path):
    stage = output / 'bootstrap-stage'
    first = output / 'mio-A'
    return [('bootstrap-stage', stage, [seed, 'build', PACKAGE, '--bunko-root', root / 'bunko', '-o', stage]),
            ('cli-A', first, [stage, first])]
