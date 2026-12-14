"""SRA→FASTQ conversion and compression — ``fasterq-dump`` + ``pigz`` wrappers.

The conversion step in the SRA branch of the process loop. External tools are
shelled out, never reimplemented (Section 3.6).

Since 0.1.16 a conversion is a Run-level transaction (see :mod:`adaptiseq.commit`):
``fasterq-dump`` and ``pigz`` run inside a staging directory, every exit code is
checked, and the files reach the output directory, followed by the manifest and
``success.log``, only when both tools succeeded. A failed conversion is recorded in
``fail.log``; nothing it wrote is left behind.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zlib
from pathlib import Path
from typing import Dict, List, Optional

from . import commit
from .console import bright_red, green
from .errors import ConvertError
from .logs import in_success, mark_fail, mark_success, remove_from_success
from .options import RunContext

# The same flags as before (-S is --split-files).
FASTERQ_ARGS = ["-S", "--include-technical"]


def conversion_requested(ctx: RunContext) -> bool:
    """True when this invocation turns ``.sra`` files into FASTQ (-q, -e or -g)."""
    opts = ctx.options
    return bool(opts.fastq or opts.merge is not None or opts.gzip)


def contract(ctx: RunContext) -> Dict:
    """What the user asked the conversion to produce. A committed Run is reused
    only for the same contract (so ``-q`` output is not taken for ``-g``)."""
    return {
        "format": "fastq.gz" if ctx.options.gzip else "fastq",
        "split": "split-files",
        "technical": True,
        "converter": "fasterq-dump",
    }


def _outputs(staging: Path, srr: str, suffix: str) -> List[str]:
    """The Run's FASTQ files in ``staging``: ``SRR.fastq`` and ``SRR_<n>.fastq``
    (with ``suffix`` ``.fastq`` or ``.fastq.gz``), matched exactly so that
    ``SRR123`` never picks up ``SRR1234``'s files."""
    pat = re.compile(re.escape(srr) + r"(?:_[0-9]+)?" + re.escape(suffix) + r"$")
    return sorted(p.name for p in staging.iterdir() if p.is_file() and pat.match(p.name))


def _tool_version(tool: str) -> str:
    try:
        out = subprocess.run(
            [tool, "--version"], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (out.stdout or out.stderr or "").strip()
    return text.splitlines()[-1].strip() if text else ""


def _run_tool(ctx: RunContext, cmd: List[str], cwd: Path, log: Path, what: str) -> None:
    """Run one tool; raise :class:`ConvertError` unless it exits 0.

    Output goes to the terminal as before unless ``-Q``; with ``-Q`` it goes to
    ``log`` (kept only on failure, inside staging, which is then removed — so the
    tail of it is put in the error message)."""
    quiet = ctx.options.quiet
    try:
        if quiet:
            with open(log, "ab") as fh:
                rc = subprocess.run(cmd, cwd=str(cwd), stdout=fh, stderr=subprocess.STDOUT).returncode
        else:
            rc = subprocess.run(cmd, cwd=str(cwd)).returncode
    except OSError as exc:
        raise ConvertError(f"{what} could not be started: {exc}") from exc
    if rc != 0:
        reason = f"killed by signal {-rc}" if rc < 0 else f"exit code {rc}"
        tail = ""
        if quiet:
            try:
                lines = log.read_text(errors="replace").strip().splitlines()
                tail = (": " + lines[-1].strip()) if lines else ""
            except OSError:
                pass
        raise ConvertError(f"{what} failed ({reason}){tail}")


# ------------------------------------------------- output of 0.1.15 and earlier

def _run_row(ctx: RunContext, srr: str) -> Dict[str, str]:
    """``srr``'s row of the saved metadata table (ENA filereport or NCBI runinfo),
    keyed by column name; empty when there is no table or no row."""
    tsv = ctx.metadata_tsv()
    try:
        lines = tsv.read_text(errors="replace").splitlines()
    except OSError:
        return {}
    if not lines:
        return {}
    header = lines[0].split("\t")
    for ln in lines[1:]:
        cols = ln.split("\t")
        if cols and cols[0] == srr:
            return dict(zip(header, cols))
    return {}


def _count_records(path: Path) -> Optional[int]:
    """FASTQ records in ``path`` (``.fastq`` or a ``.fastq.gz`` of one or more
    gzip members), or ``None`` when the file is damaged: a gzip stream that is
    corrupt or cut off inside a member, or text that does not end on a whole
    4-line record."""
    gz = path.name.endswith(".gz")
    newlines = 0
    last = b""
    try:
        with open(path, "rb") as fh:
            d = zlib.decompressobj(31) if gz else None
            in_member = False          # inside a gzip member not yet finished
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                if not gz:
                    newlines += chunk.count(b"\n")
                    last = chunk[-1:]
                    continue
                while chunk:
                    in_member = True
                    out = d.decompress(chunk)
                    if out:
                        newlines += out.count(b"\n")
                        last = out[-1:]
                    if d.eof:          # member complete; the rest starts the next one
                        chunk = d.unused_data
                        d = zlib.decompressobj(31)
                        in_member = False
                    else:
                        chunk = b""
            if in_member:
                return None            # cut off inside a member
    except (OSError, zlib.error):
        return None
    if newlines == 0 or last != b"\n" or newlines % 4:
        return None
    return newlines // 4


def check_legacy(ctx: RunContext, srr: str) -> Optional[List[str]]:
    """The Run's FASTQ files already in the output folder, if they are complete.

    adaptiSeq 0.1.15 and earlier wrote converted FASTQ without a manifest (and
    logged success before converting), so its output cannot be trusted as is.
    It is accepted when: every file decodes to the end and ends on a whole
    record; a paired Run (or any Run with a ``_1`` file) has both ``_1`` and
    ``_2`` with the same number of records; and, when the metadata gives the
    Run's spot count, each mate (or the single file) has exactly that many.
    Returns the file names, or ``None`` to convert again.
    """
    suffix = ".fastq.gz" if ctx.options.gzip else ".fastq"
    files = _outputs(ctx.workdir, srr, suffix)
    if not files:
        return None
    row = _run_row(ctx, srr)
    layout = (row.get("library_layout") or row.get("LibraryLayout") or "").upper()
    spots_s = (row.get("read_count") or row.get("spots") or "").strip()
    spots = int(spots_s) if spots_s.isdigit() else None

    counts = {}
    for name in files:
        n = _count_records(ctx.path(name))
        if n is None:
            return None
        counts[name] = n
    m1, m2 = f"{srr}_1{suffix}", f"{srr}_2{suffix}"
    if layout == "PAIRED" or m1 in counts:
        if m1 not in counts or m2 not in counts or counts[m1] != counts[m2]:
            return None
        if spots is not None and counts[m1] != spots:
            return None
    else:
        single = f"{srr}{suffix}"
        if single not in counts:
            return None
        if spots is not None and counts[single] != spots:
            return None
    return files


def maybe_convert(ctx: RunContext, srr: str, *, record_success: bool = True) -> Optional[bool]:
    """Convert ``SRR`` to FASTQ (and compress if ``-g``) as one transaction.

    Runs only when ``-q``/``-e``/``-g`` is set and the ``.sra`` file exists. Returns
    ``None`` when there was nothing to convert, ``True`` when the Run is committed
    (now, or by an earlier run for the same request) and ``False`` when conversion
    failed (the Run is then in ``fail.log``).

    ``record_success``: append the Run to ``success.log`` once committed. The
    caller passes ``False`` with ``-k``, which never logs a success (as before).
    """
    opts = ctx.options
    reporter = ctx.reporter
    sra_file = ctx.path(srr)
    if not (conversion_requested(ctx) and sra_file.is_file()):
        return None
    want = contract(ctx)
    if commit.is_committed(ctx.workdir, srr, want):
        reporter.info(
            f"{green('Note')}: {srr} has already been converted, skip conversion"
        )
        if record_success and not in_success(ctx.workdir, srr):
            mark_success(ctx.workdir, srr)
        return True

    if commit.read_manifest(ctx.workdir, srr) is None:
        adopted = check_legacy(ctx, srr)
        if adopted is not None:
            commit.adopt(ctx.workdir, srr, adopted, {
                "contract": want,
                "source": {"name": srr, "size": sra_file.stat().st_size},
                "adopted": "existing output (adaptiSeq 0.1.15 or earlier) passed the checks",
            })
            reporter.info(
                f"{green('Note')}: {srr} was converted by an earlier run and its files are "
                f"complete ({', '.join(adopted)}), skip conversion"
            )
            if record_success and not in_success(ctx.workdir, srr):
                mark_success(ctx.workdir, srr)
            return True

    # We are about to actually convert a .sra file. fasterq-dump is only needed
    # here — a -g run that got its bytes as direct ENA .fastq.gz never reaches
    # this point (no .sra file), so needs-based preflight does not require it
    # upfront. Surface a clean "install sra-tools" message instead of letting the
    # subprocess raise a bare FileNotFoundError.
    from .preflight import check_software

    check_software("fasterq-dump", "sra-tools")
    if opts.gzip:
        check_software("pigz", "pigz")

    with commit.run_lock(ctx.workdir, srr):
        staging = commit.new_staging(ctx.workdir, srr)
        try:
            files = _convert_in(ctx, srr, sra_file, staging)
            record = {
                "contract": want,
                "source": {"name": srr, "size": sra_file.stat().st_size},
                "tools": {
                    "fasterq-dump": _tool_version("fasterq-dump"),
                    **({"pigz": _tool_version("pigz")} if opts.gzip else {}),
                },
                "threads": opts.threads,
            }
            commit.commit(ctx.workdir, srr, staging, files, record)
        except ConvertError as exc:
            commit.forget(ctx.workdir, srr)
            reporter.info(
                bright_red(f"{srr} conversion failed: {exc.message}, save Run ID in fail.log")
            )
            remove_from_success(ctx.workdir, srr)
            mark_fail(ctx.workdir, srr)
            ctx.failed = True
            return False
        finally:
            commit.remove_staging(staging)

    reporter.info(f"{green('Note')}: {srr} converted: {', '.join(files)}")
    if record_success and not in_success(ctx.workdir, srr):
        mark_success(ctx.workdir, srr)
    return True


def _convert_in(ctx: RunContext, srr: str, sra_file: Path, staging: Path) -> List[str]:
    """fasterq-dump (and pigz) inside ``staging``; return the output file names."""
    opts = ctx.options
    reporter = ctx.reporter
    log = staging / f"{srr}.convert.log"
    tmp = staging / "tmp"
    tmp.mkdir()

    reporter.info(
        f"{green('Note')}: Converting {srr} to fastq files using {opts.threads} threads"
    )
    src = os.path.realpath(str(sra_file))
    cmd = (
        ["fasterq-dump", "-p"] + FASTERQ_ARGS
        + ["-e", str(opts.threads), "-t", str(tmp), "-O", str(staging), src]
    )
    _run_tool(ctx, cmd, staging, log, "fasterq-dump")
    shutil.rmtree(tmp, ignore_errors=True)

    fastqs = _outputs(staging, srr, ".fastq")
    if not fastqs:
        raise ConvertError("fasterq-dump exited 0 but wrote no FASTQ file")
    if not opts.gzip:
        return fastqs

    for name in fastqs:
        reporter.info(
            f"{green('Note')}: Compressing {name} to {name}.gz "
            f"using {opts.threads} threads, may take a while"
        )
        _run_tool(ctx, ["pigz", "-p", str(opts.threads), name], staging, log, f"pigz ({name})")
    gz = _outputs(staging, srr, ".fastq.gz")
    if len(gz) != len(fastqs) or _outputs(staging, srr, ".fastq"):
        raise ConvertError(
            f"pigz did not produce every .fastq.gz (expected {len(fastqs)}, found {len(gz)})"
        )
    return gz
