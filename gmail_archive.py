#!/usr/bin/env python3
"""
gmail_archive.py - copy Gmail messages from one account to another over IMAP.

Typical use: move mail older than 10 years into a second (free) Gmail account,
then delete it from the main account to free up storage. You can also pick
messages with any Gmail search, e.g. everything from an old phone company.

The copies keep:
  * the original received date
  * read / answered / starred state
  * your labels (recreated in the destination)
  * Inbox / Sent / Drafts membership, as labels <Archive>/Inbox, <Archive>/Sent, ...
Everything copied also gets an archive label ("Archive" by default), so it's
easy to find and count. Nothing lands in the destination inbox.

It NEVER deletes or changes anything in the source account. Deleting is a
separate, manual step that `verify` tells you how to do once it's safe.

Progress is saved, so you can stop at any time (Ctrl-C, closed laptop, Gmail's
daily upload limit) and run `copy` again to carry on.

Quick start (asks questions and walks you through everything):
  python3 gmail_archive.py setup

Or by hand:
  python3 gmail_archive.py plan   --source old@gmail.com                     # mail older than 10 years
  python3 gmail_archive.py plan   --source old@gmail.com --job verizon --search "from:verizon.com"
  python3 gmail_archive.py copy   --dest archive@gmail.com --until-done
  python3 gmail_archive.py verify
  python3 gmail_archive.py status

Passwords: use an app password for each account (not your normal password).
They're read from GMAIL_SRC_APP_PASSWORD / GMAIL_DEST_APP_PASSWORD, the macOS
Keychain (service "gmail_archive"), or asked for. They're never written to disk.
"""

import argparse
import datetime as dt
import getpass
import imaplib
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import time

# imaplib caps response lines at 1 MB; a SEARCH over decades of mail returns one
# very long line of UIDs, so raise the cap.
imaplib._MAXLINE = 200_000_000

HOST = "imap.gmail.com"
STATE_DIR = os.environ.get("GMAIL_ARCHIVE_HOME") or os.path.join(os.path.expanduser("~"), ".gmail-archive")
DEFAULT_JOB = "archive"
DEFAULT_LABEL = "Archive"
DEFAULT_YEARS = 10

KEEP_FLAGS = {"\\Seen", "\\Answered", "\\Flagged"}  # \Flagged == starred in Gmail
# Google documents a 500 MB/day IMAP upload limit for Workspace accounts and publishes none for
# personal Gmail; we assume the same and stay under it. Google also discourages bulk IMAP uploads,
# so don't raise this. https://knowledge.workspace.google.com/admin/gmail/gmail-bandwidth-limits
DEFAULT_MAX_MB = 450
FETCH_BATCH = 500
MAX_RECONNECTS = 5
MAX_CONSECUTIVE_FAILURES = 5
QUOTA_HINTS = ("OVERQUOTA", "THROTTLED", "BANDWIDTH", "LIMIT", "TOO MANY")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
KEYCHAIN_SERVICE = "gmail_archive"
GB = 2**30  # Google's "GB" (storage pages, the 15 GB free tier) is really GiB

APP_PASSWORD_HELP = """\
You need an "app password" for {who}. It's a 16-letter password just for this tool,
and you can revoke it at any time.
  1. Turn on 2-Step Verification:  https://myaccount.google.com/signinoptions/twosv
  2. Create an app password:       https://myaccount.google.com/apppasswords
     (any name is fine, e.g. "mail archive"). Copy the 16 letters it shows.
Sign in to that page as {who}. If you use several Google accounts in one browser,
check the account picture in the top-right corner."""


# ---------------------------------------------------------------- IMAP parsing

def q(s: str) -> str:
    """Quote a string for use as an IMAP argument."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _qbytes(b: bytes) -> bytes:
    return b'"' + b.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


_ATOM = re.compile(rb'[^ ()"]+')


def tokenize(data: bytes):
    """Parse an IMAP response line (no literals) into nested lists of strings."""
    pos = 0

    def parse_list():
        nonlocal pos
        items = []
        while pos < len(data):
            c = data[pos:pos + 1]
            if c == b" ":
                pos += 1
            elif c == b"(":
                pos += 1
                items.append(parse_list())
            elif c == b")":
                pos += 1
                return items
            elif c == b'"':
                pos += 1
                buf = bytearray()
                while pos < len(data) and data[pos:pos + 1] != b'"':
                    if data[pos:pos + 1] == b"\\":
                        pos += 1
                    buf += data[pos:pos + 1]
                    pos += 1
                pos += 1
                items.append(buf.decode("utf-8", "replace"))
            else:
                m = _ATOM.match(data, pos)
                items.append(m.group().decode("utf-8", "replace"))
                pos = m.end()
        return items

    return parse_list()


def join_fetch_response(data):
    """imaplib splits responses around literals; stitch each message back into one
    line, turning any (small) literal into a quoted string."""
    msgs = []
    for item in data:
        if item is None:
            continue
        if isinstance(item, tuple):
            head, lit = item
            piece = re.sub(rb"\{\d+\}$", b"", head) + _qbytes(lit)
        else:
            piece = item
        if re.match(rb"^\d+ \(", piece) or not msgs:
            msgs.append(piece)
        else:
            msgs[-1] += piece
    return msgs


def parse_fetch(raw: bytes) -> dict:
    toks = tokenize(raw)
    lst = toks[1]
    return {str(k).upper(): v for k, v in zip(lst[0::2], lst[1::2])}


def imap_date(d: dt.date) -> str:
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def extract_message_id(body: bytes):
    header = body.split(b"\r\n\r\n", 1)[0]
    m = re.search(rb"^Message-ID:\s*(<[^>]+>)", header, re.I | re.M)
    return m.group(1).decode("ascii", "replace") if m else None


def map_labels(labels, prefix):
    """Source labels -> labels for the copy. System folders become sub-labels of the
    archive label so nothing lands in the destination's real Inbox."""
    system = {"\\Inbox": f"{prefix}/Inbox", "\\Sent": f"{prefix}/Sent", "\\Draft": f"{prefix}/Drafts"}
    out = [prefix]
    for lab in labels:
        if lab in system:
            out.append(system[lab])
        elif lab.startswith("\\"):
            continue  # \Important, \Starred (carried as \Flagged), etc.
        elif lab != prefix:
            out.append(lab)
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------- selection

def years_ago(n, today=None):
    today = today or dt.date.today()
    try:
        return today.replace(year=today.year - n)
    except ValueError:  # Feb 29
        return today.replace(year=today.year - n, day=28)


class Selection:
    """Which source messages a job copies: a date cutoff, a Gmail search, or both."""

    def __init__(self, before=None, search=None):
        self.before = dt.date.fromisoformat(before) if isinstance(before, str) and before else before or None
        self.search = (search or "").strip() or None

    def describe(self):
        parts = []
        if self.search:
            parts.append(f'matching "{self.search}"')
        if self.before:
            parts.append(f"received before {self.before:%Y-%m-%d}")
        return "messages " + " and ".join(parts)

    def imap_criteria(self):
        """(criteria, literal) for UID SEARCH. A non-ASCII Gmail search has to be sent
        as a UTF-8 literal, which imaplib appends to the end of the command."""
        crit = ["BEFORE", imap_date(self.before)] if self.before else []
        if not self.search:
            return crit, None
        if self.search.isascii():
            return ["X-GM-RAW", q(self.search)] + crit, None
        return ["CHARSET", "UTF-8"] + crit + ["X-GM-RAW"], self.search.encode("utf-8")

    def gmail_query(self, before=None):
        """The same selection as you'd type it into Gmail's search box."""
        before = before or self.before
        parts = []
        if self.search:
            parts.append(f"({self.search})" if before else self.search)
        if before:
            parts.append(f"before:{before:%Y/%m/%d}")
        return " ".join(parts)


def gmail_label_query(name):
    """Gmail search term for a label name: 'Bills/Phone Co' -> label:bills-phone-co"""
    return "label:" + re.sub(r"[\s/]+", "-", name.strip()).lower()


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "job"


# ---------------------------------------------------------------- connections

def connect(user, pw):
    m = imaplib.IMAP4_SSL(HOST, timeout=180)
    m.login(user, pw)
    return m


def find_special(m, flag):
    typ, data = m.list()
    for line in data:
        if isinstance(line, tuple):
            line = line[0]
        toks = tokenize(line)
        if flag in toks[0]:
            return toks[-1]
    return None


def find_all_mail(m):
    name = find_special(m, "\\All")
    if not name:
        raise SystemExit("Couldn't find the 'All Mail' folder. In Gmail (web), go to Settings > Labels "
                         "and tick 'Show in IMAP' next to All Mail.")
    return name


PASSWORDS = {}  # filled by `setup` so later steps in the same run don't ask again


def keychain_password(account):
    """macOS only. Store one with:  security add-generic-password -s gmail_archive -a <email> -w"""
    if sys.platform != "darwin":
        return None
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def get_password(env, who):
    pw = PASSWORDS.get(who.lower()) or os.environ.get(env) or keychain_password(who)
    if not pw:
        if not sys.stdin.isatty():
            raise SystemExit(f"No app password for {who}: set ${env}, store it in the macOS Keychain "
                             f"(service '{KEYCHAIN_SERVICE}'), or run this in a terminal so it can ask.")
        pw = getpass.getpass(f"App password for {who} (typing is hidden): ")
    pw = pw.replace(" ", "")
    PASSWORDS[who.lower()] = pw
    return pw


def is_quota_error(e) -> bool:
    s = str(e).upper()
    return any(h in s for h in QUOTA_HINTS)


NETWORK_ERRORS = (imaplib.IMAP4.abort, OSError, socket.timeout, ssl.SSLError, EOFError)


def keep_awake():
    """Stop the computer going to sleep from inactivity while this process runs.
    (Closing a laptop lid will usually still put it to sleep.)"""
    if sys.platform == "darwin":
        try:
            subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            print("Keeping this Mac awake while copying (closing the lid will still put it to sleep).")
            return
        except OSError:
            pass
    elif sys.platform == "win32":
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        print("Keeping this PC awake while copying.")
        return
    print("Note: couldn't stop this computer from sleeping; change its power settings if it's a laptop.")


# ---------------------------------------------------------------- state

def job_path(job):
    return os.path.join(STATE_DIR, f"{job}.db")


def acquire_lock(job):
    """Only one run at a time touches a job's state."""
    f = open(job_path(job) + ".lock", "w")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f"Another run of job '{job}' is already going; exiting.")
    return f  # keep the file object alive to hold the lock


def open_db(job, must_exist=False):
    path = job_path(job)
    if must_exist and not os.path.exists(path):
        raise SystemExit(f"No job called '{job}' yet. Run `setup` or `plan` first "
                         f"(or `status` to list jobs).")
    os.makedirs(STATE_DIR, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS msgs(
            gm_msgid TEXT PRIMARY KEY,
            src_uid INTEGER, size INTEGER, internaldate TEXT,
            labels TEXT, flags TEXT,
            status TEXT NOT NULL DEFAULT 'pending',   -- pending|inflight|done|failed|missing
            message_id TEXT, dest_uid INTEGER, error TEXT, updated TEXT);
    """)
    return db


def meta_get(db, k):
    r = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else None


def meta_set(db, k, v):
    db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    db.commit()


def setting(db, args, name, required=True):
    """A setting is fixed on first use so later runs can't silently change it."""
    given = getattr(args, name, None)
    stored = meta_get(db, name)
    if stored and given and given != stored:
        raise SystemExit(f"--{name.replace('_', '-')} {given} differs from this job's saved value {stored}. "
                         f"Use a different --job, or delete {job_path(args.job)} to start this job over.")
    val = stored or given
    if not val and required:
        raise SystemExit(f"--{name.replace('_', '-')} is required the first time you run job '{args.job}'.")
    if val and not stored:
        meta_set(db, name, val)
    return val


def get_selection(db, args):
    """Fixed on a job's first run. The date cutoff alone may be moved later (e.g. to
    archive a few more years); the search can't change, since that's a different job."""
    if meta_get(db, "selection_fixed"):
        stored = Selection(meta_get(db, "before"), meta_get(db, "search"))
        if args.search and args.search.strip() != (stored.search or ""):
            raise SystemExit(f"Job '{args.job}' already uses {stored.describe()}. "
                             f"Use a different --job for a different search.")
        if args.before and dt.date.fromisoformat(args.before) != stored.before:
            if not stored.before:
                raise SystemExit(f"Job '{args.job}' has no date cutoff; use a different --job.")
            # Copied messages stay recorded. The not-yet-copied queue is dropped and rebuilt
            # by a fresh scan (uidvalidity is cleared so --no-scan can't skip that).
            print(f"Changing cutoff from {stored.before} to {args.before}.")
            db.execute("DELETE FROM msgs WHERE status != 'done'")
            db.execute("DELETE FROM meta WHERE k='uidvalidity'")
            meta_set(db, "before", args.before)
            stored.before = dt.date.fromisoformat(args.before)
        return stored

    before = args.before
    if not before and not args.search:
        before = years_ago(DEFAULT_YEARS).isoformat()
    sel = Selection(before, args.search)
    meta_set(db, "before", sel.before.isoformat() if sel.before else "")
    meta_set(db, "search", sel.search or "")
    meta_set(db, "selection_fixed", "1")
    return sel


def archive_label(db, args):
    if not meta_get(db, "label") and not getattr(args, "label", None):
        args.label = DEFAULT_LABEL
    return setting(db, args, "label")


def mark(db, gm_msgid, status, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    sql = f"UPDATE msgs SET status=?, updated=?{', ' + cols if cols else ''} WHERE gm_msgid=?"
    db.execute(sql, (status, dt.datetime.now().isoformat(timespec="seconds"), *fields.values(), gm_msgid))
    db.commit()


def status_counts(db):
    rows = dict(db.execute("SELECT status, COUNT(*) FROM msgs GROUP BY status").fetchall())
    return {k: rows.get(k, 0) for k in ("done", "pending", "inflight", "failed", "missing")}


def print_status(db):
    print("\nStatus: " + ", ".join(f"{k} {v:,}" for k, v in status_counts(db).items()))


# ---------------------------------------------------------------- scanning

def current_uidvalidity(m) -> str:
    """Call right after SELECT. If this value changes, saved UIDs no longer point at the
    same messages and a rescan is required."""
    typ, data = m.response("UIDVALIDITY")
    return data[0].decode() if data and data[0] else ""


def check_uidvalidity(src, db):
    saved, now = meta_get(db, "uidvalidity"), current_uidvalidity(src)
    if not saved or saved != now:
        raise SystemExit("The source mailbox's message numbering has changed since the last scan "
                         "(or there was no scan). Run `copy` once without --no-scan.")


def search_source(src, sel):
    crit, literal = sel.imap_criteria()
    if literal is not None:
        src.literal = literal
    typ, data = src.uid("SEARCH", *crit)
    if typ != "OK":
        raise SystemExit(f"Gmail rejected the search {sel.gmail_query()!r}: {data}")
    return data[0].split() if data and data[0] else []


def scan(src, db, sel):
    """Find every source message in the selection and record its metadata."""
    all_mail = find_all_mail(src)
    src.select(q(all_mail), readonly=True)
    meta_set(db, "uidvalidity", current_uidvalidity(src))
    scan_started = dt.date.today().isoformat()
    uids = search_source(src, sel)
    print(f"Scanning {len(uids):,} {sel.describe()} ...", flush=True)
    for i in range(0, len(uids), FETCH_BATCH):
        chunk = b",".join(uids[i:i + FETCH_BATCH]).decode()
        typ, data = src.uid("FETCH", chunk, "(X-GM-MSGID X-GM-LABELS FLAGS INTERNALDATE RFC822.SIZE)")
        for raw in join_fetch_response(data):
            f = parse_fetch(raw)
            if "UID" not in f or "X-GM-MSGID" not in f:
                continue
            db.execute("""
                INSERT INTO msgs(gm_msgid, src_uid, size, internaldate, labels, flags)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(gm_msgid) DO UPDATE SET src_uid=excluded.src_uid, size=excluded.size,
                    internaldate=excluded.internaldate, labels=excluded.labels, flags=excluded.flags
            """, (f["X-GM-MSGID"], int(f["UID"]), int(f.get("RFC822.SIZE", 0)), f.get("INTERNALDATE"),
                  json.dumps(f.get("X-GM-LABELS", [])), json.dumps(f.get("FLAGS", []))))
        db.commit()
        print(f"  {min(i + FETCH_BATCH, len(uids)):,}/{len(uids):,}", end="\r", flush=True)
    print()
    # Mail arriving after this date isn't in the list, so the delete search must stop here.
    meta_set(db, "last_scan", scan_started)
    return len(uids)


def mailbox_bytes(m, name):
    """Total size of every message in one mailbox (one FETCH for the lot)."""
    typ, data = m.select(q(name), readonly=True)
    if typ != "OK" or not data or not data[0] or int(data[0]) == 0:
        return 0
    typ, data = m.uid("FETCH", "1:*", "(RFC822.SIZE)")
    total = 0
    for raw in join_fetch_response(data or []):
        mt = re.search(rb"RFC822\.SIZE (\d+)", raw)
        total += int(mt.group(1)) if mt else 0
    return total


def account_quota(m):
    """(used, limit) in bytes from IMAP GETQUOTAROOT, or None. Google's storage is shared by
    Gmail, Drive and Photos, so this should be the whole account, not just Gmail."""
    try:
        typ, data = m.getquotaroot("INBOX")
    except (imaplib.IMAP4.error, AttributeError):
        return None
    # imaplib gives [[QUOTAROOT lines], [QUOTA lines]], e.g. b'"" (STORAGE 1234 15728640)' (KiB).
    flat = b" ".join(x for item in (data or []) for x in (item if isinstance(item, list) else [item])
                     if isinstance(x, bytes))
    mt = re.search(rb"STORAGE (\d+) (\d+)", flat)
    return (int(mt.group(1)) * 1024, int(mt.group(2)) * 1024) if typ == "OK" and mt else None


def storage_usage(m):
    """How much of the account Gmail is using: All Mail plus Spam and Trash, which Gmail keeps
    outside All Mail but still counts."""
    folders = {"All Mail": find_all_mail(m), "Spam": find_special(m, "\\Junk"),
               "Trash": find_special(m, "\\Trash")}
    parts = {k: mailbox_bytes(m, v) for k, v in folders.items() if v}
    return {"gmail": sum(parts.values()), "parts": parts, "quota": account_quota(m)}


def gib(b):
    return f"{b / GB:.2f} GB"


def print_storage(account, job_bytes, usage):
    """What share of the account this job frees, so it's clear whether it's worth doing."""
    gmail, quota = usage["gmail"], usage["quota"]
    print(f"\nStorage in {account} (compare with https://one.google.com/storage):")
    print(f"  Gmail uses about {gib(gmail)} ("
          + ", ".join(f"{k} {gib(v)}" for k, v in usage["parts"].items()) + ")")
    # If Google's figure is smaller than Gmail alone, it isn't the whole-account figure.
    if quota and quota[1] and quota[0] >= gmail * 0.9:
        used, limit = quota
        print(f"  The whole account (Gmail, Drive and Photos) uses {gib(used)} of {gib(limit)} "
              f"({used / limit:.0%}); Gmail is about {min(gmail / used, 1) if used else 0:.0%} of that.")
    else:
        used = limit = None
        print("  (Google didn't report the whole account's usage. See https://one.google.com/storage "
              "for Drive and Photos.)")
    if gmail:
        print(f"  This job moves {gib(job_bytes)}: about {min(job_bytes / gmail, 1):.0%} of your Gmail"
              + (f", {min(job_bytes / used, 1):.0%} of everything in the account." if used else "."))
    if used and limit:
        after = max(used - job_bytes, 0)
        print(f"  Once you've deleted it and emptied Trash: about {gib(after)} used of {gib(limit)} "
              f"({after / limit:.0%}).")
        if job_bytes < 0.1 * used:
            print("  That frees less than a tenth of the account. If space is the goal, check "
                  "Drive and Photos too, or move more mail (an earlier date or a wider search).")


# ---------------------------------------------------------------- commands

def cmd_plan(args):
    db = open_db(args.job)
    sel = get_selection(db, args)
    label = archive_label(db, args)
    source = setting(db, args, "source")
    src = connect(source, get_password("GMAIL_SRC_APP_PASSWORD", source))
    scan(src, db, sel)
    print("Measuring how much space Gmail uses ...", flush=True)
    usage = storage_usage(src)
    src.logout()

    n, size = db.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM msgs").fetchone()
    left = db.execute("SELECT COALESCE(SUM(size),0) FROM msgs WHERE status!='done'").fetchone()[0]
    print(f"\nJob '{args.job}': {sel.describe()}")
    print(f"  {n:,} messages, {gib(size)}")
    print(f"  At ~{DEFAULT_MAX_MB} MB/day that's about {max(1, -(-left // (DEFAULT_MAX_MB * 1e6))):.0f} day(s) "
          f"of copying.")
    print(f"  Copies will be labelled '{label}' in the destination account.")
    print_storage(source, size, usage)
    print(f"\nTo double-check, search for this in Gmail (web) as {source}:")
    print(f"    {sel.gmail_query()}")
    print("  (Gmail shows conversations rather than messages, and its dates can be off by a few hours "
          "near the cutoff, so the count won't match exactly.)")
    if size > 14 * GB:
        print("\nWARNING: that's more than a free Gmail account's 15 GB. Narrow the selection "
              "(e.g. an earlier --before date).")

    years = {}
    for date, sz, status in db.execute("SELECT internaldate, size, status FROM msgs"):
        y = date.strip().split("-")[2][:4] if date else "?"
        c, b, d = years.get(y, (0, 0, 0))
        years[y] = (c + 1, b + (sz or 0), d + (sz or 0 if status == "done" else 0))
    print("\nBy year (cumulative = everything up to and including that year, not yet copied):")
    cum = 0
    for y in sorted(years):
        c, b, d = years[y]
        cum += b - d
        print(f"  {y}  {c:>8,} msgs  {b / GB:6.2f} GB   cumulative to copy {cum / GB:6.2f} GB"
              f"{'  (already copied)' if d == b else ''}")

    counts = {}
    for (labels,) in db.execute("SELECT labels FROM msgs"):
        for lab in map_labels(json.loads(labels), label):
            counts[lab] = counts.get(lab, 0) + 1
    print("\nLabels the copies will get:")
    for lab, c in sorted(counts.items(), key=lambda x: -x[1])[:40]:
        print(f"  {c:>8,}  {lab}")
    if len(counts) > 40:
        print(f"  ... and {len(counts) - 40} more")
    print_status(db)


def copied_by_other_jobs(job, dest):
    """Message-IDs that other jobs already copied into the same destination account."""
    mids = set()
    for f in os.listdir(STATE_DIR):
        if not f.endswith(".db") or f[:-3] == job:
            continue
        other = sqlite3.connect(os.path.join(STATE_DIR, f))
        try:
            if (meta_get(other, "dest") or "").lower() == dest.lower():
                mids.update(r[0] for r in other.execute(
                    "SELECT message_id FROM msgs WHERE status='done' AND message_id IS NOT NULL"))
        except sqlite3.Error:
            pass
        finally:
            other.close()
    return mids


class Session:
    def __init__(self, db, job, source, dest, sel, label):
        self.db, self.source, self.dest, self.sel, self.label = db, source, dest, sel, label
        self.src_pw = get_password("GMAIL_SRC_APP_PASSWORD", source)
        self.dest_pw = get_password("GMAIL_DEST_APP_PASSWORD", dest)
        self.src = self.dst = None
        # Gmail merges an upload into an existing message with the same Message-ID and
        # drops the new labels, so mail another job already archived is relabelled instead.
        self.elsewhere = copied_by_other_jobs(job, dest)

    def open(self, rescan):
        self.close()
        self.src = connect(self.source, self.src_pw)
        if rescan:
            scan(self.src, self.db, self.sel)
        else:
            self.src.select(q(find_all_mail(self.src)), readonly=True)
            check_uidvalidity(self.src, self.db)
        self.dst = connect(self.dest, self.dest_pw)
        self.dst.create(q(self.label))
        typ, _ = self.dst.select(q(self.label))
        if typ != "OK":
            raise SystemExit(f"Couldn't create/select label '{self.label}' in {self.dest}")
        self.ensure_labels()
        self.resolve_inflight()

    def close(self):
        for m in (self.src, self.dst):
            try:
                if m:
                    m.logout()
            except Exception:
                pass
        self.src = self.dst = None

    def ensure_labels(self):
        needed = set()
        for (labels,) in self.db.execute("SELECT labels FROM msgs WHERE status!='done'"):
            needed.update(map_labels(json.loads(labels), self.label))
        for lab in sorted(needed):
            self.dst.create(q(lab))  # returns NO if it already exists; that's fine

    def find_in_dest(self, message_id):
        if not message_id:
            return None
        typ, data = self.dst.uid("SEARCH", "X-GM-RAW", q(f"rfc822msgid:{message_id}"))
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        return int(uids[-1]) if uids else None

    def resolve_inflight(self):
        """A message interrupted mid-copy may or may not have landed. Check before retrying."""
        rows = self.db.execute("SELECT gm_msgid, message_id FROM msgs WHERE status='inflight'").fetchall()
        for gm_msgid, mid in rows:
            uid = self.find_in_dest(mid)
            if uid:
                print(f"  interrupted message {mid} already arrived; finishing it")
                self.apply_labels(gm_msgid, uid)
                mark(self.db, gm_msgid, "done", dest_uid=uid)
            else:
                mark(self.db, gm_msgid, "pending")

    def apply_labels(self, gm_msgid, dest_uid):
        (labels,) = self.db.execute("SELECT labels FROM msgs WHERE gm_msgid=?", (gm_msgid,)).fetchone()
        extra = [lab for lab in map_labels(json.loads(labels), self.label) if lab != self.label]
        if extra:
            typ, data = self.dst.uid("STORE", str(dest_uid), "+X-GM-LABELS",
                                     "(" + " ".join(q(lab) for lab in extra) + ")")
            if typ != "OK":
                raise imaplib.IMAP4.error(f"label STORE failed: {data}")

    def label_existing(self, gm_msgid, mid):
        """Add this job's labels to a copy already in the destination. Returns its UID
        under this job's label, or None if it isn't there after all."""
        self.dst.select(q(find_all_mail(self.dst)))
        try:
            typ, data = self.dst.uid("SEARCH", "X-GM-RAW", q(f"rfc822msgid:{mid}"))
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            if not uids:
                return None
            (labels,) = self.db.execute("SELECT labels FROM msgs WHERE gm_msgid=?", (gm_msgid,)).fetchone()
            typ, data = self.dst.uid("STORE", uids[-1].decode(), "+X-GM-LABELS",
                                     "(" + " ".join(q(lab) for lab in map_labels(json.loads(labels),
                                                                                 self.label)) + ")")
            if typ != "OK":
                raise imaplib.IMAP4.error(f"label STORE failed: {data}")
        finally:
            self.dst.select(q(self.label))
        return self.find_in_dest(mid)

    def copy_one(self, gm_msgid, src_uid, internaldate, flags):
        typ, data = self.src.uid("FETCH", str(src_uid), "(BODY.PEEK[])")
        body = next((it[1] for it in data if isinstance(it, tuple)), None)
        if body is None:
            mark(self.db, gm_msgid, "missing", error="no longer in source")
            return 0
        mid = extract_message_id(body)
        mark(self.db, gm_msgid, "inflight", message_id=mid)
        if mid and mid in self.elsewhere:
            uid = self.label_existing(gm_msgid, mid)
            if uid:
                mark(self.db, gm_msgid, "done", dest_uid=uid, error=None)
                return 0

        keep = [f for f in json.loads(flags) if f in KEEP_FLAGS]
        typ, resp = self.dst.append(q(self.label), "(" + " ".join(keep) + ")" if keep else None,
                                    '"' + internaldate + '"', body)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"APPEND failed: {resp}")
        m = re.search(rb"APPENDUID \d+ (\d+)", resp[0] or b"")
        dest_uid = int(m.group(1)) if m else self.find_in_dest(mid)
        if dest_uid:
            self.apply_labels(gm_msgid, dest_uid)
        mark(self.db, gm_msgid, "done", dest_uid=dest_uid, error=None if dest_uid else "labels not applied")
        return len(body)


def copy_pass(db, s, max_mb):
    """Copy until done, out of budget, or stopped. Returns (reason, copied, bytes)."""
    if not s.src:
        s.open(rescan=False)
    budget = max_mb * 1_000_000
    sent = copied = failures = reconnects = 0
    total_pending = db.execute("SELECT COUNT(*) FROM msgs WHERE status='pending'").fetchone()[0]
    print(f"{total_pending:,} messages to copy; upload budget this run: {max_mb} MB", flush=True)
    started = time.time()
    reason = "done"
    try:
        while True:
            row = db.execute("""SELECT gm_msgid, src_uid, size, internaldate, flags FROM msgs
                                WHERE status='pending' ORDER BY src_uid LIMIT 1""").fetchone()
            if not row:
                print("\nAll messages copied.")
                break
            gm_msgid, src_uid, size, internaldate, flags = row
            if sent and sent + size > budget:
                print(f"\nReached this run's {max_mb} MB budget.")
                reason = "budget"
                break
            try:
                sent += s.copy_one(gm_msgid, src_uid, internaldate, flags)
                copied += 1
                failures = 0
            except NETWORK_ERRORS as e:
                reconnects += 1
                if reconnects > MAX_RECONNECTS:
                    print(f"\nToo many connection drops ({e}).")
                    reason = "network"
                    break
                print(f"\nConnection dropped ({e}); reconnecting in {10 * reconnects}s ...", flush=True)
                time.sleep(10 * reconnects)
                s.open(rescan=False)
                continue
            except imaplib.IMAP4.error as e:
                if is_quota_error(e):
                    mark(db, gm_msgid, "pending")
                    print(f"\nGmail says we've hit its daily limit ({e}).")
                    reason = "quota"
                    break
                mark(db, gm_msgid, "failed", error=str(e)[:500])
                print(f"\n  failed: uid {src_uid} ({size / 1e6:.1f} MB): {e}", flush=True)
                failures += 1
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    print("Several failures in a row; stopping so you can take a look.")
                    reason = "failures"
                    break
                continue

            if copied % 25 == 0:
                rate = sent / max(1, time.time() - started) / 1e6
                left = total_pending - copied
                print(f"  copied {copied:,} of {total_pending:,} ({left:,} left)  {sent / 1e6:,.0f} MB  "
                      f"({rate:.2f} MB/s)   ", end="\r", flush=True)
    finally:
        s.close()
    print(f"This run: {copied:,} messages, {sent / 1e6:,.0f} MB.")
    return reason, copied, sent


def cmd_copy(args):
    db = open_db(args.job)
    sel = get_selection(db, args)
    label = archive_label(db, args)
    source = setting(db, args, "source")
    dest = setting(db, args, "dest")
    if source.lower() == dest.lower():
        raise SystemExit("Source and destination are the same account.")

    s = Session(db, args.job, source, dest, sel, label)
    if args.no_scan and not db.execute("SELECT 1 FROM msgs LIMIT 1").fetchone():
        raise SystemExit("--no-scan needs a previous scan; run `plan` or `copy` without it first.")
    if args.until_done or args.keep_awake:
        keep_awake()
    try:
        s.open(rescan=not args.no_scan)
        if args.retry_failed:
            # 'missing' ones may have reappeared under a new UID; the rescan refreshes src_uid.
            db.execute("UPDATE msgs SET status='pending', error=NULL WHERE status IN ('failed','missing')")
            db.commit()

        network_retries = 0
        while True:
            pass_started = time.time()
            reason, copied, _ = copy_pass(db, s, args.max_mb)
            print_status(db)
            if reason == "done":
                print("\nNext: run `verify` to check everything arrived before deleting anything.")
                return
            if not args.until_done or reason == "failures":
                if reason in ("budget", "quota"):
                    print("Run `copy` again in about 24 hours to continue.")
                elif reason == "network":
                    print("Run `copy` again later to continue; progress is saved.")
                return
            if reason == "network":
                network_retries = 0 if copied else network_retries + 1
                if network_retries > 6:
                    print("The connection keeps failing; stopping. Run `copy` again later.")
                    return
                wait = 30 * 60
            else:
                network_retries = 0
                wait = max(3600, pass_started + 24 * 3600 + 300 - time.time())
            resume = dt.datetime.now() + dt.timedelta(seconds=wait)
            print(f"Waiting until {resume:%a %d %b %H:%M} to continue (Gmail's daily limit). "
                  f"Leave this window open; Ctrl-C to stop.", flush=True)
            time.sleep(wait)
            print(f"\n--- resuming {dt.datetime.now():%Y-%m-%d %H:%M}", flush=True)
    except KeyboardInterrupt:
        print("\nStopped. Progress is saved; run `copy` again to continue.")
        print_status(db)
    finally:
        s.close()


def cmd_verify(args):
    db = open_db(args.job, must_exist=True)
    dest = meta_get(db, "dest")
    label = meta_get(db, "label") or DEFAULT_LABEL
    sel = Selection(meta_get(db, "before"), meta_get(db, "search"))
    if not dest:
        raise SystemExit("Nothing to verify yet; run `copy` first.")
    print(f"Job '{args.job}': {sel.describe()}")
    print_status(db)

    dst = connect(dest, get_password("GMAIL_DEST_APP_PASSWORD", dest))
    dst.select(q(label), readonly=True)
    typ, data = dst.uid("SEARCH", "ALL")
    present = {int(u) for u in (data[0] or b"").split()}
    done = db.execute("SELECT COUNT(*) FROM msgs WHERE status='done'").fetchone()[0]
    total = db.execute("SELECT COUNT(*) FROM msgs").fetchone()[0]
    print(f"Label '{label}' in {dest} holds {len(present):,} messages; this job recorded {done:,} as copied.")

    lost = [r for r in db.execute("""SELECT gm_msgid, dest_uid, internaldate, size, message_id FROM msgs
                                     WHERE status='done' ORDER BY src_uid""")
            if r[1] not in present]

    # Gmail merges messages on upload when they share a Message-ID (or, without one, are
    # identical). A missing message is fine if a twin made it across.
    survivors = [(d, s, mid) for uid, d, s, mid in db.execute(
        "SELECT dest_uid, internaldate, size, message_id FROM msgs WHERE status='done'") if uid in present]
    present_keys = set(survivors)
    present_mids = {mid for _, _, mid in survivors if mid}

    def has_twin(r):
        return (r[2], r[3], r[4]) in present_keys or (r[4] is not None and r[4] in present_mids)

    merged = [r for r in lost if has_twin(r)]
    lost = [r for r in lost if not has_twin(r)]
    if merged:
        print(f"{len(merged):,} message(s) were duplicates in the source (same Message-ID); "
              f"Gmail kept one copy of each. That's normal.")
    if lost:
        print(f"\n{len(lost)} copied message(s) are no longer under '{label}' in {dest}:")
        where = {}
        for name, flag in (("Trash", "\\Trash"), ("Spam", "\\Junk")):
            folder = find_special(dst, flag)
            if not folder:
                continue
            dst.select(q(folder), readonly=True)
            for _, _, _, _, mid in lost:
                if mid and mid not in where:
                    typ, d = dst.uid("SEARCH", "HEADER", "Message-ID", q(mid))
                    if typ == "OK" and d and d[0]:
                        where[mid] = name
        for gm_msgid, uid, date, size, mid in lost[:100]:
            print(f"  {date}  {size / 1e6:6.2f} MB  {mid or '(no Message-ID)'}"
                  f"{'  -> in ' + where[mid] if mid in where else ''}")
        if len(lost) > 100:
            print(f"  ... and {len(lost) - 100} more")
        found = len([1 for r in lost if r[4] in where])
        print(f"  {found} found in Trash/Spam; {len(lost) - found} not found there"
              f" (messages without a Message-ID can't be looked up).")
        if args.requeue:
            for r in lost:
                mark(db, r[0], "pending", dest_uid=None, error=None)
            print(f"  Re-queued {len(lost)} for the next `copy` run.")
        else:
            print("  Run `verify --requeue` to mark these for copying again.")
    dst.logout()

    bad = db.execute("""SELECT status, internaldate, size, message_id, error FROM msgs
                        WHERE status IN ('failed','missing') OR error IS NOT NULL""").fetchall()
    if bad:
        print(f"\n{len(bad)} message(s) need a look:")
        for st, date, size, mid, err in bad[:50]:
            print(f"  [{st}] {date}  {size / 1e6:.1f} MB  {mid}  {err or ''}")
        print("  'failed' = still in the source but not copied; try `copy --retry-failed`.")
        print("  'missing' = deleted from the source after the scan, so deleting can't lose it.")

    # 'missing' = no longer in the source, so deleting the source can't lose them.
    gone = db.execute("SELECT COUNT(*) FROM msgs WHERE status='missing'").fetchone()[0]
    if done + gone == total and total and not lost and not any(b[0] == "failed" for b in bad):
        print_delete_steps(db, sel)
    else:
        print("\nNOT FINISHED. Don't delete anything from the source account yet.")


def delete_query(db, sel):
    """Gmail search that matches only what this job copied: the job's selection, stopped
    a day before the cutoff and before the last scan (newer mail wasn't copied). The
    extra day covers Gmail's search using a different time zone from IMAP."""
    last_scan = dt.date.fromisoformat(meta_get(db, "last_scan"))
    limit = min(d for d in (sel.before, last_scan) if d) - dt.timedelta(days=1)
    return sel.gmail_query(before=limit)


def print_delete_steps(db, sel):
    source = meta_get(db, "source")
    print(f"""
ALL CLEAR: everything this job selected is safely in the archive account.

To free up space, in Gmail (web) signed in as {source}:
  1. Settings (gear) > See all settings > General > Conversation view: OFF > Save.
     This matters: with it on, deleting an old conversation also deletes its newer replies,
     which were NOT copied.
  2. Search for exactly:
         {delete_query(db, sel)}
  3. Tick the select-all box, click "Select all conversations that match this search",
     then Delete.
  4. Wait a few days, look around the archive account, then empty Trash. The space only
     comes back once Trash is emptied (Gmail also empties it by itself after 30 days).
  5. Turn Conversation view back on if you like it.""")


def cmd_status(args):
    jobs = sorted(f[:-3] for f in os.listdir(STATE_DIR) if f.endswith(".db")) if os.path.isdir(STATE_DIR) else []
    if not jobs:
        print(f"No jobs yet (looked in {STATE_DIR}). Run `setup` to start one.")
        return
    for job in jobs:
        db = open_db(job)
        sel = Selection(meta_get(db, "before"), meta_get(db, "search"))
        c = status_counts(db)
        left = db.execute("SELECT COALESCE(SUM(size),0) FROM msgs WHERE status='pending'").fetchone()[0]
        print(f"{job}: {meta_get(db, 'source') or '?'} -> {meta_get(db, 'dest') or '(not set yet)'}, "
              f"label '{meta_get(db, 'label') or DEFAULT_LABEL}'")
        print(f"    {sel.describe()}")
        print("    " + ", ".join(f"{k} {v:,}" for k, v in c.items()) + f"   ({gib(left)} still to copy)")
    print(f"\n(Saved progress lives in {STATE_DIR})")


# ---------------------------------------------------------------- setup wizard

def ask(prompt, default=None, check=None):
    while True:
        ans = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip() or (default or "")
        if not ans:
            continue
        err = check(ans) if check else None
        if not err:
            return ans
        print(f"  {err}")


def yes(prompt, default=False):
    ans = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not ans else ans.startswith("y")


def valid_email(s):
    return None if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s) else "That doesn't look like an email address."


def valid_date(s):
    try:
        if dt.date.fromisoformat(s) >= dt.date.today():
            return "Pick a date in the past."
    except ValueError:
        return "Use the form YYYY-MM-DD, e.g. 2016-01-01."


def login_check(who, env):
    while True:
        pw = get_password(env, who)
        try:
            m = connect(who, pw)
            find_all_mail(m)
            m.logout()
            print(f"  Signed in to {who}. ")
            return
        except imaplib.IMAP4.error as e:
            PASSWORDS.pop(who.lower(), None)
            print(f"  That didn't work ({e}). Check you created the app password while signed in as "
                  f"{who}, and paste it again.")
            if not sys.stdin.isatty() or not yes("  Try again?", True):
                raise SystemExit(1)


def cmd_setup(args):
    print(__doc__.split("\n\n")[1])
    print("\nThis copies mail. It never deletes anything; you do that yourself at the end, once "
          "`verify` says it's safe.\n")

    source = ask("Email address to move mail OUT of (your main account)", check=valid_email)
    dest = ask("Email address to move mail INTO (the archive account)", check=valid_email)
    if source.lower() == dest.lower():
        raise SystemExit("Those are the same account.")
    print("\nIf you haven't made the archive account yet, create a free one at "
          "https://accounts.google.com/signup first.\n")

    print("Which mail should move?")
    print(f"  1. Everything older than a number of years (recommended; the default is {DEFAULT_YEARS})")
    print("  2. Everything older than a specific date")
    print("  3. Mail from a particular sender or company (e.g. an old phone or utility company)")
    print("  4. Mail with a particular Gmail label")
    print("  5. Any Gmail search (advanced: anything you'd type into Gmail's search box)")
    choice = ask("Choose 1-5", "1", lambda s: None if s in "12345" and len(s) == 1 else "Type a number from 1 to 5.")

    before = search = None
    job, label = DEFAULT_JOB, DEFAULT_LABEL
    if choice == "1":
        n = ask("How many years of mail do you want to KEEP in your main account?", str(DEFAULT_YEARS),
                lambda s: None if s.isdigit() and 0 < int(s) < 100 else "Type a whole number of years.")
        before = years_ago(int(n)).isoformat()
    elif choice == "2":
        before = ask("Move mail received before (YYYY-MM-DD)", check=valid_date)
    else:
        if choice == "3":
            who = ask("Sender's address or domain (e.g. verizon.com or billing@verizon.com)")
            search = f"from:{who}"
            name = who.split("@")[-1].split(".")[0]
        elif choice == "4":
            lab = ask("Label name, exactly as it appears in Gmail")
            search = gmail_label_query(lab)
            name = lab.split("/")[-1]
        else:
            print("  Tip: try it in Gmail's search box first and check the results are what you expect.")
            search = ask("Gmail search")
            name = "search"
        job = slug(name)
        label = f"{DEFAULT_LABEL}/{name.strip().title()}" if choice != "5" else DEFAULT_LABEL
        if yes("Only move the older ones (e.g. keep the last couple of years in your main account)?"):
            before = ask("Only move mail received before (YYYY-MM-DD)", check=valid_date)

    print("\nIn the archive account, the copies get a label so they're easy to find, and anything "
          "that was in your Inbox or Sent goes under it (e.g. Archive/Sent).")
    label = ask("Label for the copies", label)
    job = ask("Short name for this job (used in the commands below)", job,
              lambda s: None if re.fullmatch(r"[A-Za-z0-9_-]+", s) else "Letters, numbers, - and _ only.")
    if os.path.exists(job_path(job)):
        db = open_db(job)
        existing = Selection(meta_get(db, "before"), meta_get(db, "search"))
        new = Selection(before, search)
        if meta_get(db, "selection_fixed") and (existing.search, existing.before) != (new.search, new.before):
            raise SystemExit(f"There's already a job called '{job}' ({existing.describe()}). Run setup again "
                             f"and choose a different job name.")

    print("\n" + APP_PASSWORD_HELP.format(who=source))
    login_check(source, "GMAIL_SRC_APP_PASSWORD")
    print("\nNow the same for the archive account. Sign in to Google as that account first "
          "(a private/incognito window makes this easier).")
    print(APP_PASSWORD_HELP.format(who=dest).split("\n", 2)[2])
    login_check(dest, "GMAIL_DEST_APP_PASSWORD")

    run = argparse.Namespace(job=job, source=source, dest=dest, before=before, search=search, label=label,
                             max_mb=DEFAULT_MAX_MB, retry_failed=False, no_scan=True,
                             until_done=True, keep_awake=True, requeue=False)
    lock = acquire_lock(job)  # noqa: F841
    print("\nLooking through your mail (read-only); this can take a while for a big mailbox ...\n")
    cmd_plan(run)
    db = open_db(job)
    setting(db, run, "dest")

    me = f"python3 {os.path.basename(sys.argv[0]) or 'gmail_archive.py'}"
    jobarg = "" if job == DEFAULT_JOB else f" --job {job}"
    print(f"""
Next, the copy. It moves about {DEFAULT_MAX_MB} MB a day (Gmail's limit), so a big mailbox
takes several days. You can:
  * leave it running in this window. It waits out each daily limit by itself. Keep
    the computer plugged in (and a laptop's lid open). If it stops for any reason,
    start it again with:
        {me} copy{jobarg} --until-done
  * or stop now and run that command whenever you like. Progress is always saved.

When it's done, check it with:
        {me} verify{jobarg}""")
    if yes("\nStart copying now?", True):
        cmd_copy(run)


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--job", default=DEFAULT_JOB,
                        help=f"name for this archive job, so you can run several (default: {DEFAULT_JOB})")

    select = argparse.ArgumentParser(add_help=False)
    select.add_argument("--source", help="account to copy FROM")
    select.add_argument("--before", help=f"copy mail received before this date, YYYY-MM-DD "
                                         f"(default when there's no --search: {DEFAULT_YEARS} years ago)")
    select.add_argument("--search", help='copy mail matching this Gmail search, e.g. "from:verizon.com"')
    select.add_argument("--label", help=f"label for the copies in the destination (default: {DEFAULT_LABEL})")

    sub.add_parser("setup", parents=[common], help="step-by-step guided setup (start here)"
                   ).set_defaults(func=cmd_setup, lock=False)

    sp = sub.add_parser("plan", parents=[common, select], help="dry run: count and size what would be copied")
    sp.set_defaults(func=cmd_plan, lock=True)

    sc = sub.add_parser("copy", parents=[common, select], help="copy messages (resumable)")
    sc.add_argument("--dest", help="account to copy INTO")
    sc.add_argument("--max-mb", type=int, default=DEFAULT_MAX_MB, help=f"upload budget per day/run (default {DEFAULT_MAX_MB}; Gmail's limit is about 500)")
    sc.add_argument("--until-done", action="store_true",
                    help="keep going, waiting out Gmail's daily limit, until everything is copied")
    sc.add_argument("--keep-awake", action="store_true", help="stop the computer sleeping while copying")
    sc.add_argument("--retry-failed", action="store_true")
    sc.add_argument("--no-scan", action="store_true",
                    help="skip rescanning the source; copy from the list saved by the last scan")
    sc.set_defaults(func=cmd_copy, lock=True)

    sv = sub.add_parser("verify", parents=[common], help="check the copies, and say when it's safe to delete")
    sv.add_argument("--requeue", action="store_true",
                    help="mark copied messages that are missing from the destination for re-copying")
    sv.set_defaults(func=cmd_verify, lock=False)

    sub.add_parser("status", help="list jobs and their progress").set_defaults(func=cmd_status, lock=False)

    args = p.parse_args()
    if getattr(args, "before", None) and valid_date(args.before):
        p.error(f"--before: {valid_date(args.before)}")
    try:
        if args.lock:
            os.makedirs(STATE_DIR, exist_ok=True)
            lock = acquire_lock(args.job)  # noqa: F841 (held until exit)
            print(f"--- {args.cmd} ({args.job}) started {dt.datetime.now():%Y-%m-%d %H:%M}", flush=True)
        args.func(args)
    except imaplib.IMAP4.error as e:
        if "AUTHENTICATIONFAILED" in str(e).upper() or "Invalid credentials" in str(e):
            sys.exit("Login failed. Use an app password (not your normal password); see `setup` for how.")
        raise
    except KeyboardInterrupt:
        sys.exit("\nStopped.")


if __name__ == "__main__":
    main()
