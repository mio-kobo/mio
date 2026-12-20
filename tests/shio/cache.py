"""Exercise the native CLI's Shio cache location, reuse, and cleanup."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CACHE_FILES = {".shio-owner", ".shio_log", ".shio_sources", "interfaces.mioi", "frontend.mochi", "native"}


def bucket(root):
    entries = list((root / "builds").glob("*/*"))
    assert len(entries) == 1, entries
    entry = entries[0]
    assert len(entry.name) == 64 and entry.parent.name == entry.name[:2], entry
    assert {file.name for file in entry.iterdir()} == CACHE_FILES, entry
    return entry


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--native", type=Path, required=True)
    executable = parser.parse_args().native.resolve()
    with tempfile.TemporaryDirectory(prefix="mio-shio-cli-") as temporary:
        scratch = Path(temporary).resolve()
        project = scratch / "project"
        project.mkdir()
        (project / "main.mio").write_text("chant(42);\n", encoding="utf-8")
        home = scratch / "home"
        env = dict(os.environ, HOME=str(home), XDG_CACHE_HOME=str(home / "xdg"),
                   LOCALAPPDATA=str(home / "local"), USERPROFILE=str(home))
        env.pop("MIO_CACHE", None)
        system = os.uname().sysname if os.name != "nt" else "Windows"
        default = {
            "Darwin": home / "Library" / "Caches",
            "Linux": home / "xdg",
            "Windows": home / "local",
        }[system] / "mio" / "shio"

        def run(*args, status=0):
            result = subprocess.run([executable, *args], cwd=project, env=env,
                                    capture_output=True, text=True, timeout=60)
            assert result.returncode == status, (args, result.stdout, result.stderr)
            return result.stdout

        def build(*options, output="app", expected_hit=False):
            stdout = run("build", "main.mio", "--bunko-root", str(ROOT / "bunko"),
                         "-o", output, "--verbose", *options)
            assert ("SHIO_CACHE_HIT" in stdout.splitlines()) == expected_hit, stdout
            return (project / output).read_bytes()

        full = build()
        assert build("--incremental") == full
        assert build("--incremental", output="second", expected_hit=True) == full
        manifest = bucket(default) / ".shio_sources"
        if hasattr(os, "mkfifo"):
            source = project / "main.mio"
            source.unlink()
            os.mkfifo(source)
            run("build", "main.mio", "--bunko-root", str(ROOT / "bunko"), "--incremental", status=1)
            source.unlink()
            source.write_text("chant(42);\n", encoding="utf-8")
            manifest.unlink()
            os.mkfifo(manifest)
            assert build("--incremental", expected_hit=True) == full
            assert manifest.is_fifo()
            manifest.unlink()
        assert {file.name for file in project.iterdir()} == {"main.mio", "app", "second"}
        run("clean", "--cache")
        assert not list(default.iterdir()), default

        override = scratch / "environment" / "cache"
        explicit = scratch / "explicit" / "cache"
        env["MIO_CACHE"] = str(override)
        assert build("--incremental", "--cache-dir", str(explicit)) == full
        explicit_bucket = bucket(explicit)
        assert not override.exists(), override
        assert build("--incremental") == full
        assert build("--incremental", expected_hit=True) == full
        bucket(override)
        keep = override / "keep"
        keep.write_text("user data", encoding="utf-8")
        run("clean", "--cache")
        run("clean", "--cache")
        assert list(override.iterdir()) == [keep]
        assert keep.read_text(encoding="utf-8") == "user data"
        assert explicit_bucket.is_dir()

        if os.name != "nt":
            (override / "builds").mkdir()
            (override / "builds" / explicit_bucket.parent.name).symlink_to(
                explicit_bucket.parent, target_is_directory=True)
            run("clean", "--cache")
            assert explicit_bucket.is_dir(), "cleanup traversed an aliased shard"

        run("clean", "--cache", "--cache-dir", str(explicit))
        assert not list(explicit.iterdir()), explicit
        env["MIO_CACHE"] = str(keep)
        assert build("--incremental") == full
        assert keep.read_text(encoding="utf-8") == "user data"
        for name in ("MIO_CACHE", "HOME", "XDG_CACHE_HOME", "LOCALAPPDATA", "USERPROFILE"):
            env.pop(name, None)
        assert build("--incremental") == full
        run("build", "main.mio", "--cache-dir", str(explicit), status=2)
        assert {file.name for file in project.iterdir()} == {"main.mio", "app", "second"}

    print("Shio CLI cache paths, reuse, and cleanup passed")


if __name__ == "__main__":
    main()
