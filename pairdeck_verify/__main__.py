"""Full-disk verification entry point: ``python3 -m pairdeck_verify``.

Two phases, matching the task's measurement boundary:

* ``prepare INSTRUMENT_DIR REFERENCE_DIR`` -- runs *outside* the
  measurement.  Builds the two 4 MiB instrument disks with
  ``random.Random(714)`` (one ``randbytes(4096)`` draw per lane per page,
  ascending page order, A then B) and writes a streaming reference file
  holding the expected post-correction A/B pages.
* ``run INSTRUMENT_DIR REFERENCE_DIR`` -- the measured phase.  Opens the
  library, corrects even pages on lane A and odd pages on lane B with
  the bitwise complement of that lane's original page, compacting after
  every correction.  It then re-checks every page both through
  ``pairdeck`` logical reads and by directly reading the two
  instrument disks, asserting peak extra-file size stays under 128 KiB
  and the tracemalloc peak increment stays under 1 MiB.

Any mismatch exits with a non-zero status.
"""

import argparse
import os
import random
import sys
import time
import tracemalloc

import pairdeck
from pairdeck.core import PAGES, PAGE_SIZE

REF_NAME = "reference.bin"
ORIG_NAME = "originals.bin"
EXTRA_LIMIT = 128 * 1024
MEM_LIMIT = 1024 * 1024
INSTRUMENT_FILES = {"B.img", "P.img"}


def _xor(left, right):
    return bytes(a ^ b for a, b in zip(left, right))


def _write_page(fd, data, offset):
    view = memoryview(data)
    done = 0
    while done < len(view):
        written = os.pwrite(fd, view[done:], offset + done)
        if written <= 0:
            raise OSError("short write")
        done += written


def prepare(instrument_dir, reference_dir):
    instrument_dir = os.path.abspath(instrument_dir)
    reference_dir = os.path.abspath(reference_dir)
    os.makedirs(instrument_dir, exist_ok=True)
    os.makedirs(reference_dir, exist_ok=True)
    path_b = os.path.join(instrument_dir, "B.img")
    path_p = os.path.join(instrument_dir, "P.img")
    ref_path = os.path.join(reference_dir, REF_NAME)
    orig_path = os.path.join(reference_dir, ORIG_NAME)

    rng = random.Random(714)
    fd_b = os.open(path_b, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    fd_p = os.open(path_p, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    fd_ref = os.open(ref_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    fd_orig = os.open(orig_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        for i in range(PAGES):
            a0 = rng.randbytes(PAGE_SIZE)
            b0 = rng.randbytes(PAGE_SIZE)
            p0 = _xor(a0, b0)
            offset = i * PAGE_SIZE
            _write_page(fd_b, b0, offset)
            _write_page(fd_p, p0, offset)
            # Original lanes, used later to derive correction payloads.
            _write_page(fd_orig, a0, 2 * offset)
            _write_page(fd_orig, b0, 2 * offset + PAGE_SIZE)
            # Expected current values after the verify correction.
            if i % 2 == 0:
                a_exp = bytes(x ^ 0xFF for x in a0)
                b_exp = b0
            else:
                a_exp = a0
                b_exp = bytes(x ^ 0xFF for x in b0)
            _write_page(fd_ref, a_exp, 2 * offset)
            _write_page(fd_ref, b_exp, 2 * offset + PAGE_SIZE)
        os.fsync(fd_b)
        os.fsync(fd_p)
        os.fsync(fd_ref)
        os.fsync(fd_orig)
    finally:
        os.close(fd_b)
        os.close(fd_p)
        os.close(fd_ref)
        os.close(fd_orig)
    print(
        "prepared %d pages: %s, %s; reference: %s"
        % (PAGES, path_b, path_p, ref_path)
    )


def _extra_bytes(directory):
    total = 0
    for name in os.listdir(directory):
        if name in INSTRUMENT_FILES:
            continue
        total += os.path.getsize(os.path.join(directory, name))
    return total


def run(instrument_dir, reference_dir):
    instrument_dir = os.path.abspath(instrument_dir)
    reference_dir = os.path.abspath(reference_dir)
    ref_path = os.path.join(reference_dir, REF_NAME)
    orig_path = os.path.join(reference_dir, ORIG_NAME)
    if not os.path.exists(ref_path) or not os.path.exists(orig_path):
        print("reference files missing; run the prepare phase first", file=sys.stderr)
        return 2

    # Measurement starts before the library is opened.
    tracemalloc.start()
    start = time.perf_counter()
    try:
        deck = pairdeck.open(instrument_dir)
        try:
            for i in range(PAGES):
                a0, b0 = _read_sidecar(orig_path, i)
                if i % 2 == 0:
                    deck.replace(i, "A", bytes(x ^ 0xFF for x in a0))
                else:
                    deck.replace(i, "B", bytes(x ^ 0xFF for x in b0))
                deck.compact()
                extra = _extra_bytes(instrument_dir)
                if extra > EXTRA_LIMIT:
                    print(
                        "extra-file peak %d bytes exceeds %d at page %d"
                        % (extra, EXTRA_LIMIT, i),
                        file=sys.stderr,
                    )
                    return 1

            # Full logical verification through the library.
            for i in range(PAGES):
                a_exp, b_exp = _read_sidecar(ref_path, i)
                a_got, b_got, diff = deck.read(i)
                if a_got != a_exp or b_got != b_exp:
                    print("logical mismatch on page %d" % i, file=sys.stderr)
                    return 1
                exp_diff = max(abs(x - y) for x, y in zip(a_exp, b_exp))
                if diff != exp_diff:
                    print("difference mismatch on page %d" % i, file=sys.stderr)
                    return 1

            # Direct instrument reads must already equal current values.
            fd_b = os.open(os.path.join(instrument_dir, "B.img"), os.O_RDONLY)
            fd_p = os.open(os.path.join(instrument_dir, "P.img"), os.O_RDONLY)
            try:
                for i in range(PAGES):
                    a_exp, b_exp = _read_sidecar(ref_path, i)
                    offset = i * PAGE_SIZE
                    b_disk = os.pread(fd_b, PAGE_SIZE, offset)
                    p_disk = os.pread(fd_p, PAGE_SIZE, offset)
                    if len(b_disk) != PAGE_SIZE or len(p_disk) != PAGE_SIZE:
                        print("short direct read on page %d" % i, file=sys.stderr)
                        return 1
                    if b_disk != b_exp:
                        print("direct B mismatch on page %d" % i, file=sys.stderr)
                        return 1
                    if _xor(b_disk, p_disk) != a_exp:
                        print("direct A mismatch on page %d" % i, file=sys.stderr)
                        return 1
            finally:
                os.close(fd_b)
                os.close(fd_p)
        finally:
            deck.close()

        extra = _extra_bytes(instrument_dir)
        if extra > EXTRA_LIMIT:
            print(
                "extra-file total %d bytes exceeds %d" % (extra, EXTRA_LIMIT),
                file=sys.stderr,
            )
            return 1
    finally:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    elapsed = time.perf_counter() - start

    print("all %d pages verified (logical reads + direct instrument reads)" % PAGES)
    print("elapsed: %.3f s" % elapsed)
    print("tracemalloc peak increment: %d bytes (limit %d)" % (peak, MEM_LIMIT))
    print("extra files total: %d bytes (limit %d)" % (extra, EXTRA_LIMIT))
    if peak > MEM_LIMIT:
        print("memory peak over limit", file=sys.stderr)
        return 1
    return 0


def _read_sidecar(path, page):
    """Read one (A, B) page pair from a 2*PAGE_SIZE-per-page sidecar file."""
    fd = os.open(path, os.O_RDONLY)
    try:
        offset = 2 * page * PAGE_SIZE
        a_ref = os.pread(fd, PAGE_SIZE, offset)
        b_ref = os.pread(fd, PAGE_SIZE, offset + PAGE_SIZE)
    finally:
        os.close(fd)
    return a_ref, b_ref


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pairdeck_verify")
    sub = parser.add_subparsers(dest="command", required=True)

    p_prepare = sub.add_parser("prepare", help="build disks and reference (outside measurement)")
    p_prepare.add_argument("instrument_dir")
    p_prepare.add_argument("reference_dir")

    p_run = sub.add_parser("run", help="measured correction + full verification")
    p_run.add_argument("instrument_dir")
    p_run.add_argument("reference_dir")

    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(args.instrument_dir, args.reference_dir)
        return 0
    return run(args.instrument_dir, args.reference_dir)


if __name__ == "__main__":
    sys.exit(main())
