---
name: gmail-archive
description: Guide someone through moving old (or selected) Gmail into a second Gmail account to free up storage, using the bundled gmail_archive.py IMAP copier, then deleting safely from the original. Use when someone is running out of Gmail/Google storage, wants to archive old email to another Gmail account, or wants to move all mail from a sender, label or search out of their main inbox.
---

# Gmail archive

You're helping someone move mail from their main Gmail account into a second
"archive" Gmail account, then delete it from the main one. Many of the people using
this are not technical: use plain words, give one step at a time, and say what they
should expect to see.

The tool is `gmail_archive.py`, two directories up from this skill's directory
(`<skill dir>/../../gmail_archive.py`). Find its absolute path first, and use it in every
command you give. It only needs Python 3.8+ (`python3 --version`; on Windows, `python`).

## Rules

- **Never ask for, accept, or repeat an app password in the chat.** The user types
  passwords into the script's own prompt in their own terminal window. If they paste one
  into the chat anyway, tell them to revoke it at https://myaccount.google.com/apppasswords
  and make a new one.
- **You never delete mail, and never tell them to delete until `verify` prints
  "ALL CLEAR"** for that job. Then give them the steps exactly as `verify` printed them,
  including turning **Conversation view off** first. (With it on, deleting an old conversation
  also deletes its newer replies, which weren't copied.)
- Don't edit the files in `~/.gmail-archive/` by hand.

## How it works (so you can explain and troubleshoot)

- Copies over IMAP: from the source's All Mail into the destination, preserving dates, labels and
  read/starred state. Inbox/Sent/Drafts become `<Label>/Inbox` etc., under an archive label
  (default `Archive`), so nothing lands in the destination's inbox.
- **Jobs:** each selection is a job (`--job NAME`, default `archive`) with its own progress file
  and archive label. The selection is fixed on a job's first run: `--before DATE` and/or
  `--search "<Gmail search>"`. With neither, it's mail older than 10 years.
- Gmail accepts about 450 MB/day of uploads. `copy --until-done` waits out the limit and
  continues, keeping the computer awake. Progress is saved after every message, so any
  interruption is harmless: just run `copy` again.
- `verify` compares the saved progress with the archive account and either prints the deletion
  steps and the exact search to use, or says NOT FINISHED and why.

## The conversation

1. **Understand the goal.** Is it storage? Have them check https://one.google.com/storage, because
   Drive and Photos share the same 15 GB. If Gmail is the main user, **recommend moving mail older
   than N years (default 10)**. That's simplest and frees the most space. Suggest a sender,
   label or custom search only when they have a specific reason ("my old phone company's
   bills", "everything labelled Taxes before 2018"). A search can be combined with a date
   ("keep the last two years").
2. **Archive account.** They need a second Gmail account (free: https://accounts.google.com/signup).
   Warn that a free account holds 15 GB.
3. **Run setup in their own terminal**, not through your shell tool. It prompts for passwords,
   which your shell can't answer:
   `python3 /path/to/gmail_archive.py setup`
   It explains app passwords, checks both logins, chooses the selection (date is the
   default), shows a plan, and offers to start copying. Ask them to paste the output back
   (minus any passwords) if anything looks odd.
4. **Read the plan with them.** If the total is near or over 14 GB, suggest an earlier date or
   a narrower search. Give a rough time estimate (GB ÷ 0.42 = days: `plan` shows GB as Google does, 2^30 bytes, against a
   ~450 million-byte daily limit). Suggest they compare
   with Gmail's own search using the query `plan` printed.
   The "Storage in …" section shows Gmail's share of the whole Google account and how much
   this job frees. If the job frees only a small share (it warns under 10%), the space is
   mostly in Drive or Photos, or the date needs to go further back; say so before they spend
   days copying. If it says Google didn't report the whole account's usage, have them read
   the Drive and Photos figures from https://one.google.com/storage.
5. **Copying.** On a laptop: leave `setup` / `copy --until-done` running, plugged in with the lid
   open. If it stops: `copy [--job NAME] --until-done`. On an always-on machine, a daily
   scheduled `copy --no-scan` with `GMAIL_SRC_APP_PASSWORD` / `GMAIL_DEST_APP_PASSWORD` set
   works too (see README). You *can* run `status` yourself: it needs no password.
6. **Verify** once `copy` says "All messages copied": they run `verify [--job NAME]` and you
   interpret it:
   - "duplicates in the source … Gmail kept one copy": normal, no action.
   - `[missing]`: deleted from the source after the scan; deleting can't lose them.
   - `[failed]`: run `copy --retry-failed`. A rare message Gmail refuses (often a huge or
     malformed attachment) can fail permanently; offer to help save it as an .eml first.
   - "no longer under '<label>'": someone deleted or relabelled copies in the archive.
     `verify --requeue`, then `copy`.
7. **Delete.** Only after ALL CLEAR: walk them through the printed steps, using the exact search
   `verify` printed. It is deliberately a day short of the cutoff and the last scan, so it can't
   catch mail that wasn't copied. Tell them to wait a few days and look around the archive before
   emptying Trash.
8. **More jobs.** They can run setup again with a different job name. Mail an earlier job already
   archived is relabelled in place rather than uploaded again.

On macOS, if they'd like you to run `plan`/`copy`/`verify` yourself, they can store each app password
in the Keychain from their own terminal:
`security add-generic-password -s gmail_archive -a them@gmail.com -w` (it asks for the password).
The script finds it there, and macOS may ask them to allow access the first time.

## Troubleshooting

| Message | Cause / fix |
|---|---|
| `Login failed` / `AUTHENTICATIONFAILED` | Normal password used instead of an app password, or the app password was made while signed in as the *other* account (common with several accounts in one browser: use a private window). Work/school accounts often have app passwords disabled by their admin. |
| No "App passwords" page | 2-Step Verification isn't on yet, or the account uses Advanced Protection. |
| `Couldn't find the 'All Mail' folder` | Gmail web → Settings → Labels → tick "Show in IMAP" for All Mail. |
| `Another run of job … is already going` | A copy is still running in another window (or on the server). Use that one, or stop it. |
| "hit its daily limit" | Expected. `--until-done` continues by itself; otherwise run `copy` again tomorrow. |
| `message numbering has changed` | Run `copy` once without `--no-scan`. |
| Destination full | The free 15 GB is used up. Start another archive account with an earlier date range, or pay for storage there. |
