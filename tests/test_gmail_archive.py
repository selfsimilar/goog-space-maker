"""Offline tests: parsing, selection/query building, and full plan -> copy -> verify runs
against a small fake Gmail IMAP server. Run with:  python3 -m unittest discover tests"""

import argparse
import contextlib
import datetime as dt
import io
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gmail_archive as ga  # noqa: E402


# ---------------------------------------------------------------- fake Gmail

class Msg:
    def __init__(self, gm_msgid, date, sender, labels=(), flags=(), mid=None, body_extra=""):
        self.gm_msgid, self.date, self.sender = gm_msgid, date, sender
        self.labels, self.flags = set(labels), list(flags)
        self.mid = mid or f"<{gm_msgid}@example.com>"
        self.body = (f"Message-ID: {self.mid}\r\nFrom: {sender}\r\nSubject: hi\r\n\r\nbody {body_extra}"
                     ).encode()


class Account:
    def __init__(self, msgs=()):
        self.msgs = {i + 1: m for i, m in enumerate(msgs)}  # uid -> Msg (All Mail)
        self.labels = set()
        self.next_uid = len(self.msgs) + 1
        self.quota = None  # (used, limit) in KiB, as Gmail reports it


def unq(s):
    return s[1:-1].replace('\\"', '"').replace("\\\\", "\\") if s.startswith('"') else s


class FakeIMAP:
    SPECIAL = [("\\All", "[Gmail]/All Mail"), ("\\Trash", "[Gmail]/Trash"), ("\\Junk", "[Gmail]/Spam")]

    def __init__(self, acct, appends_allowed=None):
        self.acct, self.mailbox, self.literal = acct, None, None
        self.appends_allowed = appends_allowed

    def list(self):
        lines = [f'(\\HasNoChildren {f}) "/" "{n}"'.encode() for f, n in self.SPECIAL]
        lines += [f'(\\HasNoChildren) "/" "{n}"'.encode() for n in sorted(self.acct.labels)]
        return "OK", lines

    def select(self, name, readonly=False):
        self.mailbox = unq(name)
        if self.mailbox not in ("[Gmail]/All Mail", "[Gmail]/Trash", "[Gmail]/Spam") \
                and self.mailbox not in self.acct.labels:
            return "NO", [b"no such mailbox"]
        return "OK", [str(len(self._visible())).encode()]

    def getquotaroot(self, mailbox):
        if self.acct.quota is None:
            raise ga.imaplib.IMAP4.error("GETQUOTAROOT command error: BAD")
        used, limit = self.acct.quota
        return "OK", [[b'"INBOX" ""'], [f'"" (STORAGE {used} {limit})'.encode()]]

    def response(self, code):
        return code, [b"42"]

    def create(self, name):
        self.acct.labels.add(unq(name))
        return "OK", [b""]

    def logout(self):
        pass

    def _visible(self):
        if self.mailbox == "[Gmail]/All Mail":
            return self.acct.msgs
        if self.mailbox in ("[Gmail]/Trash", "[Gmail]/Spam"):
            return {}
        return {u: m for u, m in self.acct.msgs.items() if self.mailbox in m.labels}

    def uid(self, cmd, *args):
        msgs = self._visible()
        if cmd == "SEARCH":
            args = list(args)
            if self.literal is not None:
                assert args[:2] == ["CHARSET", "UTF-8"] and args[-1] == "X-GM-RAW"
                args = args[2:] + [ga.q(self.literal.decode())]
                self.literal = None
            hits = set(msgs)
            i = 0
            while i < len(args):
                a = args[i]
                if a == "ALL":
                    i += 1
                elif a == "BEFORE":
                    cut = dt.datetime.strptime(args[i + 1], "%d-%b-%Y").date()
                    hits &= {u for u in hits if msgs[u].date < cut}
                    i += 2
                elif a == "X-GM-RAW":
                    raw = unq(args[i + 1])
                    if raw.startswith("from:"):
                        hits &= {u for u in hits if raw[5:].lower() in msgs[u].sender.lower()}
                    elif raw.startswith("label:"):
                        hits &= {u for u in hits
                                 if raw[6:] in {ga.gmail_label_query(x)[6:] for x in msgs[u].labels}}
                    elif raw.startswith("rfc822msgid:"):
                        hits &= {u for u in hits if msgs[u].mid == raw[12:]}
                    else:
                        raise AssertionError(f"fake can't do search {raw!r}")
                    i += 2
                elif a == "HEADER":
                    hits &= {u for u in hits if msgs[u].mid == unq(args[i + 2])}
                    i += 3
                else:
                    raise AssertionError(f"unknown search key {a}")
            return "OK", [" ".join(str(u) for u in sorted(hits)).encode()]
        if cmd == "FETCH":
            uids = sorted(msgs) if args[0] == "1:*" else [int(u) for u in args[0].split(",")]
            if args[1] == "(BODY.PEEK[])":
                m = msgs.get(uids[0])
                if not m:
                    return "OK", [None]
                return "OK", [(f"1 (UID {uids[0]} BODY[] {{{len(m.body)}}}".encode(), m.body), b")"]
            out = []
            for n, u in enumerate(uids, 1):
                m = msgs[u]
                labs = " ".join(ga.q(x) for x in sorted(m.labels))
                out.append(f'{n} (X-GM-MSGID {m.gm_msgid} X-GM-LABELS ({labs}) UID {u} '
                           f'FLAGS ({" ".join(m.flags)}) INTERNALDATE "{m.date:%d-%b-%Y} 10:00:00 +0000" '
                           f'RFC822.SIZE {len(m.body)})'.encode())
            return "OK", out
        if cmd == "STORE":
            uid, _, labs = args
            m = self.acct.msgs.get(int(uid))  # phantom UID from a merged upload: silently no-op
            for lab in re.findall(r'"((?:[^"\\]|\\.)*)"', labs) if m else []:
                m.labels.add(lab)
            return "OK", [b""]
        raise AssertionError(cmd)

    def append(self, mailbox, flags, date, body):
        if self.appends_allowed is not None:
            if self.appends_allowed <= 0:
                raise ga.imaplib.IMAP4.error("[OVERQUOTA] daily upload limit")
            self.appends_allowed -= 1
        mid = ga.extract_message_id(body)
        for m in self.acct.msgs.values():
            if m.mid == mid:
                # Gmail merges duplicates by Message-ID: it reports a fresh UID that never
                # appears, and the new labels are lost.
                self.acct.next_uid += 1
                return "OK", [f"[APPENDUID 1 {self.acct.next_uid - 1}] (Success)".encode()]
        d = dt.datetime.strptime(date.strip('"')[:11], "%d-%b-%Y").date()
        m = Msg(f"d{self.acct.next_uid}", d, "", labels={unq(mailbox)},
                flags=(flags or "()").strip("()").split(), mid=mid)
        m.body = body
        uid = self.acct.next_uid
        self.acct.msgs[uid] = m
        self.acct.next_uid += 1
        return "OK", [f"[APPENDUID 1 {uid}] (Success)".encode()]


SRC, DST = "me@gmail.com", "archive@gmail.com"


def sample_source():
    return Account([
        Msg(101, dt.date(2005, 3, 1), "friend@example.com", {"\\Inbox", "Friends"}, ["\\Seen"]),
        Msg(102, dt.date(2008, 6, 1), "billing@verizon.com", {"Bills/Phone"}, ["\\Seen", "\\Flagged"]),
        Msg(103, dt.date(2009, 1, 1), "me@gmail.com", {"\\Sent"}),
        Msg(104, dt.date(2012, 1, 1), "list@example.org", set(), mid="<dup@x>"),
        Msg(105, dt.date(2012, 1, 2), "list@example.org", {"Lists"}, mid="<dup@x>", body_extra="2"),
        Msg(106, dt.date(2020, 5, 5), "billing@verizon.com", {"\\Inbox"}),
        Msg(107, dt.date(2023, 7, 7), "friend@example.com", {"\\Inbox", "Friends"}),
    ])


class FakeWorld(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src, self.dst = sample_source(), Account()
        self.dest_append_limit = None
        self.sleeps = []
        patches = [
            mock.patch.object(ga, "STATE_DIR", self.tmp.name),
            mock.patch.object(ga, "connect", self.connect),
            mock.patch.object(ga, "keep_awake", lambda: None),
            mock.patch.object(ga.time, "sleep", self.sleeps.append),
            mock.patch.dict(os.environ, {"GMAIL_SRC_APP_PASSWORD": "x", "GMAIL_DEST_APP_PASSWORD": "y"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        ga.PASSWORDS.clear()
        import warnings
        warnings.simplefilter("ignore", ResourceWarning)

    def tearDown(self):
        self.tmp.cleanup()

    def connect(self, user, pw):
        if user == SRC:
            return FakeIMAP(self.src)
        imap = FakeIMAP(self.dst, self.dest_append_limit)
        if self.dest_append_limit is not None:
            # share the daily allowance across reconnects; reset by "sleeping a day"
            orig = imap.append

            def append(*a):
                if self.dest_append_limit <= 0:
                    raise ga.imaplib.IMAP4.error("[OVERQUOTA] daily upload limit")
                self.dest_append_limit -= 1
                imap.appends_allowed = None
                return orig(*a)
            imap.append = append
        return imap

    def run_cmd(self, func, **kw):
        defaults = dict(job="archive", source=SRC, dest=DST, before=None, search=None, label=None,
                        max_mb=450, retry_failed=False, no_scan=False, until_done=False,
                        keep_awake=False, requeue=False)
        defaults.update(kw)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            func(argparse.Namespace(**defaults))
        return out.getvalue()

    def dest_by_mid(self):
        return {m.mid: m for m in self.dst.msgs.values()}


# ---------------------------------------------------------------- unit tests

class Parsing(unittest.TestCase):
    def test_tokenize_labels_with_escapes(self):
        line = rb'1 (X-GM-LABELS ("\\Inbox" "Work/Old \"stuff\"" plain) UID 7)'
        f = ga.parse_fetch(line)
        self.assertEqual(f["X-GM-LABELS"], ["\\Inbox", 'Work/Old "stuff"', "plain"])
        self.assertEqual(f["UID"], "7")

    def test_map_labels(self):
        self.assertEqual(ga.map_labels(["\\Inbox", "\\Important", "Friends", "\\Sent"], "Archive/Verizon"),
                         ["Archive/Verizon", "Archive/Verizon/Inbox", "Friends", "Archive/Verizon/Sent"])

    def test_years_ago_leap_day(self):
        self.assertEqual(ga.years_ago(10, dt.date(2024, 2, 29)), dt.date(2014, 2, 28))

    def test_label_query(self):
        self.assertEqual(ga.gmail_label_query("Bills/Phone Co"), "label:bills-phone-co")


class Selections(unittest.TestCase):
    def test_date_only(self):
        s = ga.Selection("2016-01-01")
        self.assertEqual(s.imap_criteria(), (["BEFORE", "01-Jan-2016"], None))
        self.assertEqual(s.gmail_query(), "before:2016/01/01")

    def test_search_only(self):
        s = ga.Selection(None, " from:verizon.com ")
        self.assertEqual(s.imap_criteria(), (["X-GM-RAW", '"from:verizon.com"'], None))
        self.assertEqual(s.gmail_query(), "from:verizon.com")
        self.assertEqual(s.gmail_query(before=dt.date(2026, 11, 29)), "(from:verizon.com) before:2026/11/29")

    def test_both(self):
        s = ga.Selection("2020-01-01", 'from:"Verizon Wireless"')
        crit, lit = s.imap_criteria()
        self.assertEqual(crit, ["X-GM-RAW", '"from:\\"Verizon Wireless\\""', "BEFORE", "01-Jan-2020"])
        self.assertIsNone(lit)

    def test_non_ascii_search_uses_literal(self):
        crit, lit = ga.Selection("2020-01-01", "from:café.fr").imap_criteria()
        self.assertEqual(crit, ["CHARSET", "UTF-8", "BEFORE", "01-Jan-2020", "X-GM-RAW"])
        self.assertEqual(lit, "from:café.fr".encode())


# ---------------------------------------------------------------- end to end

class EndToEnd(FakeWorld):
    def test_date_job(self):
        out = self.run_cmd(ga.cmd_plan, before="2016-01-01")
        self.assertIn("5 messages", out)
        self.assertIn("before:2016/01/01", out)

        out = self.run_cmd(ga.cmd_copy)
        self.assertIn("All messages copied", out)
        d = self.dest_by_mid()
        self.assertEqual(len(d), 4)  # 104/105 share a Message-ID; Gmail keeps one
        self.assertEqual(d["<101@example.com>"].labels, {"Archive", "Archive/Inbox", "Friends"})
        self.assertEqual(d["<102@example.com>"].flags, ["\\Seen", "\\Flagged"])
        self.assertIn("Archive/Sent", d["<103@example.com>"].labels)
        self.assertNotIn("<106@example.com>", d)

        out = self.run_cmd(ga.cmd_verify)
        self.assertIn("duplicates in the source", out)
        self.assertIn("ALL CLEAR", out)
        self.assertIn("before:2015/12/31", out)
        self.assertIn("Conversation view: OFF", out)

    def test_search_job_alongside_date_job(self):
        self.run_cmd(ga.cmd_copy, before="2016-01-01")
        out = self.run_cmd(ga.cmd_copy, job="verizon", search="from:verizon.com", label="Archive/Verizon")
        self.assertIn("All messages copied", out)
        d = self.dest_by_mid()
        self.assertIn("Archive/Verizon/Inbox", d["<106@example.com>"].labels)
        # 102 was already copied by the date job: relabelled in place, not re-uploaded
        self.assertEqual(d["<102@example.com>"].labels, {"Archive", "Bills/Phone", "Archive/Verizon"})
        self.assertEqual(len(d), 5)

        out = self.run_cmd(ga.cmd_verify, job="verizon")
        self.assertIn("ALL CLEAR", out)
        yesterday = dt.date.today() - dt.timedelta(days=1)
        self.assertIn(f"(from:verizon.com) before:{yesterday:%Y/%m/%d}", out)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ga.cmd_status(argparse.Namespace())
        self.assertIn("verizon: me@gmail.com -> archive@gmail.com", out.getvalue())
        self.assertIn('matching "from:verizon.com"', out.getvalue())

    def test_search_with_date(self):
        self.run_cmd(ga.cmd_copy, job="vz", search="from:verizon.com", before="2016-01-01")
        self.assertEqual(set(self.dest_by_mid()), {"<102@example.com>"})
        out = self.run_cmd(ga.cmd_verify, job="vz")
        self.assertIn("(from:verizon.com) before:2015/12/31", out)

    def test_job_search_cannot_change(self):
        self.run_cmd(ga.cmd_plan, job="vz", search="from:verizon.com")
        with self.assertRaises(SystemExit):
            self.run_cmd(ga.cmd_plan, job="vz", search="from:att.com")

    def test_until_done_waits_out_daily_limit(self):
        self.dest_append_limit = 2

        def new_day(seconds):
            self.sleeps.append(seconds)
            self.dest_append_limit = 2
        with mock.patch.object(ga.time, "sleep", new_day):
            out = self.run_cmd(ga.cmd_copy, before="2016-01-01", until_done=True)
        self.assertIn("daily limit", out)
        self.assertIn("All messages copied", out)
        self.assertTrue(any(s >= 3600 for s in self.sleeps))
        self.assertIn("ALL CLEAR", self.run_cmd(ga.cmd_verify))

    def test_not_finished_blocks_delete(self):
        self.dest_append_limit = 1
        out = self.run_cmd(ga.cmd_copy, before="2016-01-01")
        self.assertIn("Run `copy` again in about 24 hours", out)
        out = self.run_cmd(ga.cmd_verify)
        self.assertIn("NOT FINISHED", out)
        self.assertNotIn("before:2015/12/31", out)

    def test_deleted_copy_is_reported(self):
        self.run_cmd(ga.cmd_copy, before="2016-01-01")
        for m in self.dst.msgs.values():
            if m.mid == "<103@example.com>":
                m.labels.clear()  # user removed it from the archive label
        out = self.run_cmd(ga.cmd_verify)
        self.assertIn("no longer under 'Archive'", out)
        self.assertIn("NOT FINISHED", out)


if __name__ == "__main__":
    unittest.main()


class Storage(FakeWorld):
    def test_plan_shows_share_of_account(self):
        gmail = sum(len(m.body) for m in self.src.msgs.values())
        self.src.quota = (gmail * 4 // 1024, 15 * 1024 * 1024)  # Drive/Photos hold the other 3/4
        out = self.run_cmd(ga.cmd_plan, before="2016-01-01")
        job = sum(len(m.body) for m in self.src.msgs.values() if m.date < dt.date(2016, 1, 1))
        self.assertIn("Gmail is about 25% of that", out)
        self.assertIn(f"about {job / gmail:.0%} of your Gmail", out)
        self.assertIn("Once you've deleted it and emptied Trash", out)
        self.assertNotIn("less than a tenth", out)  # ~18% of the account

    def test_plan_without_quota(self):
        out = self.run_cmd(ga.cmd_plan, before="2016-01-01")
        self.assertIn("didn't report the whole account", out)
        self.assertIn("of your Gmail", out)
        self.assertNotIn("emptied Trash: about", out)

    def test_quota_smaller_than_gmail_is_ignored(self):
        self.src.quota = (0, 15 * 1024 * 1024)
        out = self.run_cmd(ga.cmd_plan, before="2016-01-01")
        self.assertIn("didn't report the whole account", out)


class Wizard(FakeWorld):
    def run_setup(self, answers):
        answers = iter(answers)
        out = io.StringIO()
        with mock.patch("builtins.input", lambda prompt="": next(answers)), contextlib.redirect_stdout(out):
            ga.cmd_setup(argparse.Namespace(job="archive"))
        return out.getvalue()

    def test_default_path_is_years(self):
        out = self.run_setup([SRC, DST, "", "", "", "", "y"])  # enter = defaults: option 1, 10 years
        self.assertIn(f"before:{ga.years_ago(10):%Y/%m/%d}", out)
        self.assertIn("All messages copied", out)
        self.assertIn("python3", out)

    def test_sender_path(self):
        out = self.run_setup([SRC, DST, "3", "verizon.com", "n", "", "", "y"])
        self.assertIn('matching "from:verizon.com"', out)
        self.assertIn("--job verizon", out)
        d = self.dest_by_mid()
        self.assertEqual(set(d), {"<102@example.com>", "<106@example.com>"})
        self.assertIn("Archive/Verizon/Inbox", d["<106@example.com>"].labels)
        self.assertIn("ALL CLEAR", self.run_cmd(ga.cmd_verify, job="verizon"))

    def test_label_path_with_date(self):
        out = self.run_setup([SRC, DST, "4", "Bills/Phone", "y", "2016-01-01", "", "", "n"])
        self.assertIn('matching "label:bills-phone"', out)
        self.assertIn("Archive/Phone", out)
        self.assertNotIn("All messages copied", out)
