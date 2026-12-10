"""Crash-scene demonstration: ``python3 -m pairdeck_demo``.

Scenario (page 7, each byte initially A=0x33, B=0x55)::

1. A worker process opens the deck, confirms lane B -> all 0x0f and
   starts compacting.  Inside the B-page half-write callback it pauses.
2. While paused, a second (review) thread on the same shared deck reads
   the same page: difference must be 36 (|0x33-0x0f|).  It then confirms
   B -> all 0x03 and reads back difference 48 (|0x33-0x03|).
3. The worker process is hard-killed (SIGKILL), simulating a power loss
   while a page rewrite may still be in flight.
4. A brand-new process reopens the same instrument directory and must
   read back a complete 0x33 A page, a complete 0x03 B page, and the
   same difference 48 -- every previously confirmed correction survived.

The parent orchestrates the worker over stdout markers; no pairdeck
object is shared across processes.
"""

import os
import shutil
import signal
import subprocess
import sys
import threading

import pairdeck
from pairdeck.core import PAGES, PAGE_SIZE

DEMO_PAGE = 7
INIT_A = 0x33
INIT_B = 0x55
FIRST_B = 0x0F
SECOND_B = 0x03
DISK_FILES = ("B.img", "P.img")


def build_disks(directory):
    """Create the original two-disk directory with uniform per-byte pages."""
    os.makedirs(directory, exist_ok=True)
    a_page = bytes([INIT_A]) * PAGE_SIZE
    b_page = bytes([INIT_B]) * PAGE_SIZE
    p_page = bytes(x ^ y for x, y in zip(a_page, b_page))
    for name, fill in (("B.img", b_page), ("P.img", p_page)):
        fd = os.open(os.path.join(directory, name), os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            for i in range(PAGES):
                os.pwrite(fd, fill, i * PAGE_SIZE)
            os.fsync(fd)
        finally:
            os.close(fd)


def worker(directory, pause_marker, reviewed_marker):
    """Measured process: pause mid fold; a review thread acts during the pause."""
    pause_event = threading.Event()

    def on_half(filename, page):
        if page != DEMO_PAGE:
            return
        print(
            "worker: on_half(%r, %d) entered; first 2048 bytes durable, pausing"
            % (filename, page),
            flush=True,
        )
        # Tell the parent the pause point is reached, then block.
        with open(pause_marker, "w") as fh:
            fh.write("paused\n")
        pause_event.wait()
        print("worker: on_half resumed", flush=True)

    deck = pairdeck.open(directory, on_half=on_half)
    try:
        deck.replace(DEMO_PAGE, "B", bytes([FIRST_B]) * PAGE_SIZE)
        print(
            "worker: B page %d corrected to 0x%02x (confirmed)"
            % (DEMO_PAGE, FIRST_B),
            flush=True,
        )

        def review():
            # Runs on the same deck instance while the fold is paused.
            a_raw, b_raw, diff = deck.read(DEMO_PAGE)
            print(
                "review: paused read -> A=0x%02x B=0x%02x diff=%d"
                % (a_raw[0], b_raw[0], diff),
                flush=True,
            )
            assert a_raw == bytes([INIT_A]) * PAGE_SIZE
            assert b_raw == bytes([FIRST_B]) * PAGE_SIZE
            assert diff == abs(INIT_A - FIRST_B)

            deck.replace(DEMO_PAGE, "B", bytes([SECOND_B]) * PAGE_SIZE)
            a_raw, b_raw, diff = deck.read(DEMO_PAGE)
            print(
                "review: corrected B to 0x%02x, read back -> A=0x%02x B=0x%02x diff=%d"
                % (SECOND_B, a_raw[0], b_raw[0], diff),
                flush=True,
            )
            assert a_raw == bytes([INIT_A]) * PAGE_SIZE
            assert b_raw == bytes([SECOND_B]) * PAGE_SIZE
            assert diff == abs(INIT_A - SECOND_B)
            # Both review assertions are done while the fold stays paused.
            with open(reviewed_marker, "w") as fh:
                fh.write("reviewed\n")

        reviewer = threading.Thread(target=review, name="reviewer")
        reviewer.start()
        # compact() blocks inside on_half; the reviewer runs meanwhile.
        deck.compact()
        reviewer.join()
        print("worker: review-done marker", flush=True)
        print("worker: compact finished", flush=True)
    finally:
        # The parent expects to SIGKILL us while paused; reaching here
        # means the pause was never observed, which is a failure.
        deck.close()


def reopen_check(directory):
    """Fresh process state: reopen and verify the durable result."""
    deck = pairdeck.open(directory)
    try:
        a_raw, b_raw, diff = deck.read(DEMO_PAGE)
        print(
            "reopen: page %d -> A=0x%02x B=0x%02x diff=%d"
            % (DEMO_PAGE, a_raw[0], b_raw[0], diff),
            flush=True,
        )
        ok = (
            a_raw == bytes([INIT_A]) * PAGE_SIZE
            and b_raw == bytes([SECOND_B]) * PAGE_SIZE
            and diff == abs(INIT_A - SECOND_B)
        )
        # Other pages must remain untouched.
        a_other, b_other, diff_other = deck.read(0)
        other_ok = (
            a_other == bytes([INIT_A]) * PAGE_SIZE
            and b_other == bytes([INIT_B]) * PAGE_SIZE
            and diff_other == abs(INIT_A - INIT_B)
        )
        # Direct instrument read must agree without the journal.
        fd_b = os.open(os.path.join(directory, "B.img"), os.O_RDONLY)
        fd_p = os.open(os.path.join(directory, "P.img"), os.O_RDONLY)
        try:
            off = DEMO_PAGE * PAGE_SIZE
            b_disk = os.pread(fd_b, PAGE_SIZE, off)
            p_disk = os.pread(fd_p, PAGE_SIZE, off)
        finally:
            os.close(fd_b)
            os.close(fd_p)
        direct_ok = (
            b_disk == bytes([SECOND_B]) * PAGE_SIZE
            and bytes(x ^ y for x, y in zip(b_disk, p_disk))
            == bytes([INIT_A]) * PAGE_SIZE
        )
        return ok and other_ok and direct_ok
    finally:
        deck.close()


def main(argv=None):
    base = argv[0] if argv else os.path.join(os.getcwd(), "demo_workdir")
    instrument_dir = os.path.join(base, "instrument")
    pause_marker = os.path.join(base, "paused.marker")
    reviewed_marker = os.path.join(base, "reviewed.marker")

    if os.path.exists(base):
        shutil.rmtree(base)
    os.makedirs(base)
    build_disks(instrument_dir)

    worker_cmd = [
        sys.executable,
        "-m",
        "pairdeck_demo",
        "--worker",
        instrument_dir,
        pause_marker,
        reviewed_marker,
    ]
    proc = subprocess.Popen(
        worker_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    # Relay worker output until the reviewer has finished its two
    # assertions while the fold is paused, then hard-kill the worker.
    killed = False
    for line in proc.stdout:
        print(line, end="")
        if not killed and os.path.exists(reviewed_marker):
            if proc.poll() is None:
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait()
                killed = True
                print("parent: worker process hard-killed (SIGKILL)", flush=True)
    proc.wait()
    if not killed:
        print("DEMO FAILED: half-write pause / review sequence never observed", file=sys.stderr)
        return 1

    print("parent: reopening original directory in a new process state", flush=True)
    if not reopen_check(instrument_dir):
        print("DEMO FAILED: reopened readings do not match", file=sys.stderr)
        return 1
    print("DEMO OK: confirmed corrections survived the hard stop", flush=True)
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--worker":
        if len(args) != 4:
            print(
                "usage: pairdeck_demo --worker INSTRUMENT_DIR PAUSE_MARKER REVIEWED_MARKER",
                file=sys.stderr,
            )
            sys.exit(2)
        worker(args[1], args[2], args[3])
        sys.exit(0)
    sys.exit(main(args))
