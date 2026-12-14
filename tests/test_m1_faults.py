"""0.1.16: a Run is never reported as a success unless its FASTQ is complete.

Offline. ``fasterq-dump`` and ``pigz`` are replaced by small fake tools on PATH
whose behaviour is chosen per test (FAKE_FQD / FAKE_PIGZ): write normal output,
exit non-zero, kill themselves mid-write, or stop half way as on a full disk.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from adaptiseq import commit, convert, core, integrity, logs, merge
from adaptiseq.console import NullReporter
from adaptiseq.options import Options, RunContext

FAKE_FQD = r'''#!{py}
import os, signal, sys
args = sys.argv[1:]
if "--version" in args:
    print("fasterq-dump : 9.9.9-fake"); sys.exit(0)
out = args[args.index("-O") + 1]
tmp = args[args.index("-t") + 1]
src = args[-1]
run = os.path.basename(src)
mode = os.environ.get("FAKE_FQD", "paired")
with open(os.environ["FAKE_CALLS"], "a") as fh:
    fh.write("fasterq-dump " + run + "\n")
assert os.path.isdir(tmp), "temp dir must exist"
names = [run + ".fastq"] if mode == "single" else [run + "_1.fastq", run + "_2.fastq"]
rec = "@" + run + ".1\nACGT\n+\nIIII\n"
if mode == "fail":
    print("err: something went wrong", file=sys.stderr); sys.exit(3)
if mode == "empty":
    sys.exit(0)
for i, n in enumerate(names):
    with open(os.path.join(out, n), "w") as fh:
        if mode == "kill" and i == 1:
            fh.write(rec[:5]); fh.flush(); os.kill(os.getpid(), signal.SIGKILL)
        if mode == "enospc" and i == 1:
            fh.write(rec[:5]); fh.flush()
            print("fasterq-dump.3.4.1 err: storage exhausted while writing file within file system module - No space left on device", file=sys.stderr)
            sys.exit(3)
        fh.write(rec * 3)
'''

FAKE_PIGZ = r'''#!{py}
import gzip, os, signal, sys
args = sys.argv[1:]
if "--version" in args:
    print("pigz 9.9-fake"); sys.exit(0)
name = args[-1]
mode = os.environ.get("FAKE_PIGZ", "ok")
with open(os.environ["FAKE_CALLS"], "a") as fh:
    fh.write("pigz " + name + "\n")
data = open(name, "rb").read()
if mode == "fail":
    sys.exit(1)
with open(name + ".gz", "wb") as fh:
    if mode == "kill":
        fh.write(gzip.compress(data)[:10]); fh.flush(); os.kill(os.getpid(), signal.SIGKILL)
    fh.write(gzip.compress(data))
os.unlink(name)
'''


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Put fake fasterq-dump and pigz first on PATH; return the call log."""
    bin_dir = tmp_path / "_bin"
    bin_dir.mkdir()
    for name, body in (("fasterq-dump", FAKE_FQD), ("pigz", FAKE_PIGZ)):
        p = bin_dir / name
        p.write_text(body.replace("{py}", sys.executable))
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    calls = tmp_path / "_calls.txt"
    calls.write_text("")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    monkeypatch.delenv("FAKE_FQD", raising=False)
    monkeypatch.delenv("FAKE_PIGZ", raising=False)
    return calls


def _work(tmp_path) -> Path:
    w = tmp_path / "out"
    w.mkdir(parents=True, exist_ok=True)
    return w


def _ctx(workdir, **opts):
    opts.setdefault("quiet", True)
    ctx = RunContext(options=Options(**opts), reporter=NullReporter(), workdir=workdir)
    return ctx


def _sra(workdir, run="SRR0000123", payload=b"fake sra"):
    (workdir / run).write_bytes(payload)
    return run


def _ncalls(calls: Path, tool: str) -> int:
    return sum(1 for ln in calls.read_text().splitlines() if ln.startswith(tool + " "))


def _in_fail(workdir, run) -> bool:
    p = workdir / "fail.log"
    return p.exists() and any(ln.split("\t")[1] == run for ln in p.read_text().splitlines())


def _no_staging_left(workdir) -> bool:
    root = workdir / ".adaptiseq" / "staging"
    return not root.exists() or not any(root.iterdir())


# ------------------------------------------------------------------ success path

def test_gzip_conversion_commits_files_manifest_and_success(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    ctx = _ctx(w, gzip=True)
    assert convert.maybe_convert(ctx, run) is True
    names = sorted(p.name for p in w.glob(f"{run}*.fastq.gz"))
    assert names == [f"{run}_1.fastq.gz", f"{run}_2.fastq.gz"]
    assert gzip.decompress((w / names[0]).read_bytes()).startswith(b"@" + run.encode())
    assert not list(w.glob("*.fastq"))
    data = json.loads(commit.manifest_path(w, run).read_text())
    assert data["contract"] == convert.contract(ctx)
    assert [o["name"] for o in data["outputs"]] == names
    assert logs.in_success(w, run)
    assert _no_staging_left(w)
    assert not list(w.glob("fasterq.tmp*"))


def test_relative_output_directory(tmp_path, tools, monkeypatch):
    # The CLI passes -o as given; a relative path once made fasterq-dump write
    # into a nested copy of it inside staging (found on a real run).
    monkeypatch.chdir(tmp_path)
    w = Path("out")
    w.mkdir()
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert sorted(p.name for p in w.glob(f"{run}*.fastq.gz")) == [f"{run}_1.fastq.gz", f"{run}_2.fastq.gz"]
    assert _no_staging_left(w)


def test_rerun_does_not_convert_again(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 1


def test_fastq_only_rerun_does_not_convert_again(tmp_path, tools):
    # 0.1.15 looked only for .fastq.gz, so -q converted again on every re-run.
    w = _work(tmp_path)
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, fastq=True), run) is True
    assert sorted(p.name for p in w.glob(f"{run}*.fastq")) == [f"{run}_1.fastq", f"{run}_2.fastq"]
    assert convert.maybe_convert(_ctx(w, fastq=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 1


def test_single_end_output(tmp_path, tools, monkeypatch):
    monkeypatch.setenv("FAKE_FQD", "single")
    w = _work(tmp_path)
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert (w / f"{run}.fastq.gz").is_file()


def test_different_request_converts_again(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, fastq=True), run) is True
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 2
    assert (w / f"{run}_1.fastq.gz").is_file()


def test_skip_md5_commits_but_does_not_log_success(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, gzip=True, skip_md5=True), run, record_success=False) is True
    assert commit.manifest_path(w, run).is_file()
    assert not logs.in_success(w, run)


# ------------------------------------------------------------------ failures

@pytest.mark.parametrize("fqd, pigz", [
    ("fail", "ok"),       # fasterq-dump exits non-zero
    ("kill", "ok"),       # fasterq-dump killed mid-write
    ("enospc", "ok"),     # full disk: half a file, then an error
    ("empty", "ok"),      # exit 0 but no output
    ("paired", "fail"),   # pigz exits non-zero
    ("paired", "kill"),   # pigz killed mid-write (left a truncated .gz)
])
def test_failed_conversion_is_never_a_success(tmp_path, tools, monkeypatch, fqd, pigz):
    monkeypatch.setenv("FAKE_FQD", fqd)
    monkeypatch.setenv("FAKE_PIGZ", pigz)
    w = _work(tmp_path)
    run = _sra(w)
    ctx = _ctx(w, gzip=True)
    assert convert.maybe_convert(ctx, run) is False
    assert ctx.failed is True
    assert _in_fail(w, run)
    assert not logs.in_success(w, run)
    assert not list(w.glob(f"{run}*.fastq*")), "nothing partial reaches the output directory"
    assert not commit.manifest_path(w, run).exists()
    assert _no_staging_left(w)


def test_killed_pigz_then_rerun_converts_cleanly(tmp_path, tools, monkeypatch):
    w = _work(tmp_path)
    run = _sra(w)
    monkeypatch.setenv("FAKE_PIGZ", "kill")
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is False
    monkeypatch.setenv("FAKE_PIGZ", "ok")
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert logs.in_success(w, run)
    assert not _in_fail(w, run)
    for name in (f"{run}_1.fastq.gz", f"{run}_2.fastq.gz"):
        gzip.decompress((w / name).read_bytes())   # complete gzip streams


def test_failure_removes_a_stale_success_entry(tmp_path, tools, monkeypatch):
    # A Run that 0.1.15 listed in success.log before its conversion failed.
    w = _work(tmp_path)
    run = _sra(w)
    logs.mark_success(w, run)
    (w / f"{run}_1.fastq.gz").write_bytes(b"truncated")
    monkeypatch.setenv("FAKE_FQD", "fail")
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is False
    assert not logs.in_success(w, run)
    assert _in_fail(w, run)


def test_quiet_failure_message_carries_the_tool_error(tmp_path, tools, monkeypatch):
    from adaptiseq.console import ListReporter

    monkeypatch.setenv("FAKE_FQD", "enospc")
    w = _work(tmp_path)
    run = _sra(w)
    ctx = _ctx(w, gzip=True)
    ctx.reporter = ListReporter()
    convert.maybe_convert(ctx, run)
    text = "\n".join(ctx.reporter.infos + ctx.reporter.errors)
    assert "No space left on device" in text


# ------------------------------------------------------------------ crash recovery

def test_files_without_a_manifest_are_converted_again(tmp_path, tools):
    # A crash between renaming the files and writing the manifest, or a
    # directory written by 0.1.15 (success.log entry, a truncated .fastq.gz).
    w = _work(tmp_path)
    run = _sra(w)
    (w / f"{run}_1.fastq.gz").write_bytes(b"truncated")
    logs.mark_success(w, run)
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 1
    gzip.decompress((w / f"{run}_1.fastq.gz").read_bytes())
    assert (w / f"{run}_2.fastq.gz").is_file()


def test_output_changed_after_commit_is_converted_again(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    (w / f"{run}_2.fastq.gz").write_bytes(b"cut")
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 2


def test_crash_after_staging_leaves_nothing_committed(tmp_path, tools, monkeypatch):
    w = _work(tmp_path)
    run = _sra(w)

    def crash(*a, **k):
        raise KeyboardInterrupt  # the process dies before the commit
    monkeypatch.setattr(commit, "commit", crash)
    with pytest.raises(KeyboardInterrupt):
        convert.maybe_convert(_ctx(w, gzip=True), run)
    assert not list(w.glob(f"{run}*.fastq*"))
    assert not logs.in_success(w, run)
    monkeypatch.undo()


def test_old_staging_is_cleared_on_the_next_attempt(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    stale = w / ".adaptiseq" / "staging" / f"{run}.deadbeef"
    stale.mkdir(parents=True)
    (stale / f"{run}_1.fastq").write_text("half")
    other = w / ".adaptiseq" / "staging" / f"{run}4.cafe"   # a different Run
    other.mkdir()
    assert convert.maybe_convert(_ctx(w, gzip=True), run) is True
    assert not stale.exists()
    assert other.exists()


# ------------------------------------------------------------------ prefix collisions

def test_run_id_prefix_does_not_touch_the_longer_run(tmp_path, tools):
    w = _work(tmp_path)
    short, long_ = _sra(w, "SRR123"), _sra(w, "SRR1234")
    (w / "SRR1234_1.fastq").write_text("@SRR1234 plain fastq of another Run\n")
    assert convert.maybe_convert(_ctx(w, gzip=True), short) is True
    assert (w / "SRR1234_1.fastq").read_text().startswith("@SRR1234")
    assert not (w / "SRR1234_1.fastq.gz").exists()
    m = json.loads(commit.manifest_path(w, short).read_text())
    assert all(o["name"].startswith("SRR123_") for o in m["outputs"])
    assert not commit.manifest_path(w, long_).exists()


# ------------------------------------------------------------------ core loop

def _tsv(workdir, run, extra_cols=None):
    cols = {"run_accession": run, "library_layout": "PAIRED", "fastq_ftp": "", "fastq_md5": ""}
    cols.update(extra_cols or {})
    workdir.joinpath(f"{run}.metadata.tsv").write_text(
        "\t".join(cols) + "\n" + "\t".join(cols.values()) + "\n"
    )


def test_core_does_not_log_success_before_conversion(tmp_path, tools, monkeypatch):
    # 0.1.15 wrote success.log as soon as the .sra validated, then converted:
    # a failed conversion stayed a "success" and was skipped on every re-run.
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run)
    monkeypatch.setattr(integrity, "vdb_validate", lambda c, s: True)
    monkeypatch.setenv("FAKE_FQD", "fail")
    ctx = _ctx(w, gzip=True)
    core.process_accession(ctx, run)
    assert ctx.failed is True
    assert _in_fail(w, run)
    assert not logs.in_success(w, run)

    monkeypatch.setenv("FAKE_FQD", "paired")
    ctx = _ctx(w, gzip=True)
    core.process_accession(ctx, run)
    assert ctx.failed is False
    assert logs.in_success(w, run)
    assert not _in_fail(w, run)


def test_core_skips_conversion_when_the_check_fails(tmp_path, tools, monkeypatch):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run)
    monkeypatch.setattr(integrity, "vdb_validate", lambda c, s: False)
    monkeypatch.setattr(core.resolve, "download_sra", lambda c, s: None)
    ctx = _ctx(w, gzip=True)
    core.process_accession(ctx, run)
    assert _ncalls(tools, "fasterq-dump") == 0
    assert _in_fail(w, run)


def test_download_only_still_logs_success_at_the_check(tmp_path, monkeypatch):
    # No -q/-g/-e: the .sra is the final output, as before.
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run)
    monkeypatch.setattr(integrity, "vdb_validate", lambda c, s: True)
    core.process_accession(_ctx(w), run)
    assert logs.in_success(w, run)
    assert not commit.manifest_path(w, run).exists()


# ------------------------------------------------------------------ ENA .sra md5

SRA_LINK = "ftp.sra.ebi.ac.uk/vol1/srr/SRR000/123/SRR0000123"


def test_sra_md5s_takes_the_full_quality_ena_file():
    text = (
        "run_accession\tsra_ftp\tsra_md5\tsra_bytes\n"
        f"SRR0000123\t{SRA_LINK}.sralite;{SRA_LINK}\t{'a' * 32};{'b' * 32}\t5;8\n"
        "SRR0000124\t\t\t\n"
    )
    assert integrity.sra_md5s(text) == {"SRR0000123": ("b" * 32, 8)}
    assert integrity.sra_md5s("run_accession\tspots\nSRR1\t3\n") == {}


def test_ena_sra_md5_match_skips_vdb_validate(tmp_path, monkeypatch):
    w = _work(tmp_path)
    payload = b"fake sra"
    run = _sra(w, payload=payload)
    _tsv(w, run, {"sra_ftp": SRA_LINK, "sra_md5": hashlib.md5(payload).hexdigest(),
                  "sra_bytes": str(len(payload))})
    ran = []
    monkeypatch.setattr(integrity, "vdb_validate", lambda c, s: ran.append(s) or False)
    ctx = _ctx(w)
    ctx.accession = run
    assert integrity.check_sra(ctx, run, lambda: None) is True
    assert ran == []


def test_ena_sra_md5_mismatch_refetches_a_fresh_file(tmp_path):
    w = _work(tmp_path)
    good = b"good sra"
    run = _sra(w, payload=b"bad sra!")   # same size, wrong bytes
    _tsv(w, run, {"sra_ftp": SRA_LINK, "sra_md5": hashlib.md5(good).hexdigest(),
                  "sra_bytes": str(len(good))})
    ctx = _ctx(w)
    ctx.accession = run
    seen = []

    def redownload():
        seen.append((w / run).exists())
        if not (w / run).exists():
            (w / run).write_bytes(good)

    assert integrity.check_sra(ctx, run, redownload) is True
    assert seen == [False]


def test_ncbi_downloads_keep_vdb_validate(tmp_path, monkeypatch):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run, {"sra_ftp": SRA_LINK, "sra_md5": "c" * 32, "sra_bytes": "8"})
    ran = []
    monkeypatch.setattr(integrity, "vdb_validate", lambda c, s: ran.append(s) or True)
    ctx = _ctx(w, database="sra")
    ctx.accession = run
    assert integrity.check_sra(ctx, run, lambda: None) is True
    assert ran == [run]


def test_check_sra_defers_success_for_conversion(tmp_path, monkeypatch):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run)
    monkeypatch.setattr(integrity, "vdb_validate", lambda c, s: True)
    ctx = _ctx(w, gzip=True)
    ctx.accession = run
    assert integrity.check_sra(ctx, run, lambda: None, defer_success=True) is True
    assert not logs.in_success(w, run)


def test_batch_tasks_carry_the_ena_sra_md5(tmp_path, monkeypatch):
    from adaptiseq import batch

    w = _work(tmp_path)
    run = "SRR0000123"
    _tsv(w, run, {"sra_ftp": SRA_LINK, "sra_md5": "d" * 32, "sra_bytes": "8"})
    tasks = batch._resolve_one(run, Options(protocol="ftp"), w)
    assert [(t.save_path, t.md5) for t in tasks] == [(run, "d" * 32)]


# ------------------------------------------------------------------ merge

def test_interrupted_merge_leaves_no_final_file(tmp_path, monkeypatch):
    w = _work(tmp_path)
    (w / "a.fastq.gz").write_bytes(b"A" * 10)
    ctx = _ctx(w)
    with pytest.raises(FileNotFoundError):
        merge._cat(ctx, ["a.fastq.gz", "missing.fastq.gz"], "SRX1.fastq.gz")
    assert not (w / "SRX1.fastq.gz").exists()
    assert not list(w.glob(".SRX1*"))
    (w / "b.fastq.gz").write_bytes(b"B")
    merge._cat(ctx, ["a.fastq.gz", "b.fastq.gz"], "SRX1.fastq.gz")
    assert (w / "SRX1.fastq.gz").read_bytes() == b"A" * 10 + b"B"


# ------------------------------------------------------------------ 0.1.15 output

def _fq(run, n, mate=""):
    return "".join(f"@{run}.{i}{mate}\nACGT\n+\nIIII\n" for i in range(1, n + 1)).encode()


def _legacy_pair(w, run, n=3, gz=True):
    sfx = ".fastq.gz" if gz else ".fastq"
    for m in ("1", "2"):
        data = _fq(run, n, "/" + m)
        (w / f"{run}_{m}{sfx}").write_bytes(gzip.compress(data) if gz else data)
    logs.mark_success(w, run)   # 0.1.15 logged success before converting


def _legacy_ctx(w, run, **opts):
    ctx = _ctx(w, **opts)
    ctx.accession = run
    return ctx


def test_complete_legacy_output_is_adopted_not_converted(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run, {"read_count": "3"})
    _legacy_pair(w, run)
    assert convert.maybe_convert(_legacy_ctx(w, run, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 0
    m = json.loads(commit.manifest_path(w, run).read_text())
    assert "adopted" in m and [o["name"] for o in m["outputs"]] == [f"{run}_1.fastq.gz", f"{run}_2.fastq.gz"]
    # and from now on it is an ordinary committed Run
    assert convert.maybe_convert(_legacy_ctx(w, run, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 0


def test_ncbi_runinfo_columns_are_understood(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    (w / f"{run}.metadata.tsv").write_text(f"Run\tspots\tLibraryLayout\n{run}\t3\tPAIRED\n")
    _legacy_pair(w, run)
    assert convert.maybe_convert(_legacy_ctx(w, run, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 0


def test_multi_member_gzip_is_read_to_the_end(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run, {"read_count": "4"})
    for m in ("1", "2"):
        a, b = _fq(run, 2, "/" + m), _fq(run, 2, "/" + m)
        (w / f"{run}_{m}.fastq.gz").write_bytes(gzip.compress(a) + gzip.compress(b))
    assert convert.maybe_convert(_legacy_ctx(w, run, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 0


@pytest.mark.parametrize("damage", ["cut_gzip", "garbage", "one_mate", "spots", "mates_differ"])
def test_damaged_legacy_output_is_converted_again(tmp_path, tools, damage):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run, {"read_count": "3"})
    _legacy_pair(w, run)
    f2 = w / f"{run}_2.fastq.gz"
    if damage == "cut_gzip":            # pigz killed: a gzip member cut short
        f2.write_bytes(f2.read_bytes()[:-12])
    elif damage == "garbage":
        f2.write_bytes(b"not gzip at all")
    elif damage == "one_mate":
        f2.unlink()
    elif damage == "spots":             # complete files, but not the whole Run
        _tsv(w, run, {"read_count": "5"})
    elif damage == "mates_differ":
        f2.write_bytes(gzip.compress(_fq(run, 2, "/2")))
        _tsv(w, run, {"read_count": ""})
    assert convert.maybe_convert(_legacy_ctx(w, run, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 1
    assert not json.loads(commit.manifest_path(w, run).read_text()).get("adopted")


def test_plain_fastq_legacy_output(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run, {"read_count": "3"})
    _legacy_pair(w, run, gz=False)
    f1 = w / f"{run}_1.fastq"
    f1.write_bytes(f1.read_bytes()[:-7])          # last record cut
    assert convert.maybe_convert(_legacy_ctx(w, run, fastq=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 1    # converted again

    w2 = _work(tmp_path / "b")
    run2 = _sra(w2)
    _tsv(w2, run2, {"read_count": "3"})
    _legacy_pair(w2, run2, gz=False)
    assert convert.maybe_convert(_legacy_ctx(w2, run2, fastq=True), run2) is True
    assert _ncalls(tools, "fasterq-dump") == 1    # adopted, no new call


def test_single_end_legacy_output(tmp_path, tools):
    w = _work(tmp_path)
    run = _sra(w)
    _tsv(w, run, {"read_count": "3", "library_layout": "SINGLE"})
    (w / f"{run}.fastq.gz").write_bytes(gzip.compress(_fq(run, 3)))
    assert convert.maybe_convert(_legacy_ctx(w, run, gzip=True), run) is True
    assert _ncalls(tools, "fasterq-dump") == 0


def test_count_records_rejects_cut_members():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "x.fastq.gz"
        good = gzip.compress(_fq("R", 5))
        p.write_bytes(good)
        assert convert._count_records(p) == 5
        for cut in (1, 8, len(good) // 2):
            p.write_bytes(good[:-cut])
            assert convert._count_records(p) is None, cut
        p.write_bytes(good + good[:20])           # a second member cut short
        assert convert._count_records(p) is None
