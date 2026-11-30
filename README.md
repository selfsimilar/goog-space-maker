# gmail-archive

Running out of Gmail storage? Move your old mail into a second, free Gmail account,
then delete it from your main one. Nothing is lost: the copies keep their dates,
labels, read/starred state, and which ones were in your Inbox or Sent. You can still
search them any time by signing in to the archive account.

By default it moves **mail older than 10 years**. You can also pick mail with any
Gmail search, for example everything from an old phone company whose bills you
need to keep for a few years but don't want cluttering your inbox.

**It never deletes anything.** Deleting from your main account is a separate step you
do yourself, and the tool tells you exactly how once it has checked that every
message arrived safely.

## What you need

- **A second Gmail account** for the archive. A free one gives you 15 GB.
  Create one at <https://accounts.google.com/signup>.
- **Python 3.8 or newer.** That's all; nothing else to install.
  - Mac: open Terminal and type `python3 --version`. If it offers to install
    developer tools, say yes.
  - Windows: install from <https://www.python.org/downloads/> and tick
    "Add python.exe to PATH" during install. Then use `python` instead of `python3` below.
- **A computer that can stay on** for a few nights. The tool copies about 450 MB of mail
  a day, so 5 GB of mail takes about 12 days. A laptop is fine as long as it's
  plugged in with the lid open. A home server or small cloud machine works too.
- **An app password for each account** (setup explains how). These are 16-letter
  passwords just for this tool. Your normal password won't work, and you can revoke an
  app password whenever you like.

> Work or school accounts (Google Workspace) often have app passwords turned off by
> the administrator. This tool is meant for personal `@gmail.com` accounts.

## Start here

Download this folder (the green **Code** button on GitHub, then **Download ZIP**, then
unzip it), open a terminal in that folder, and run:

```
python3 gmail_archive.py setup
```

It asks a few questions, checks both logins, shows you how much mail would move
(by year and by label), how many days it will take, and how much of your
Google storage that frees (Gmail's share of the account, and what you'd be left using), then offers to start
copying. If you leave it running, it waits out Gmail's daily limit on its own and
carries on the next day.

The first question is which mail to move:

| Choice | Example | When to use it |
|---|---|---|
| **Older than N years** *(recommended)* | older than 10 years | Freeing up space. Old mail is most of what's using it. |
| Older than a date | before 2015-01-01 | The same, with an exact date. |
| From a sender or company | `verizon.com` | Records you must keep but don't need to see. |
| With a label | `Receipts/2019` | You've already sorted it. |
| Any Gmail search | `has:attachment larger:10M older_than:5y` | Anything you can type into Gmail's search box. |

For the last three, you can also choose to move only the older messages
(e.g. keep the last two years of phone bills in your main account).

You can run setup again for another job, say your old phone company after doing
the 10-year move. Each job has its own label in the archive (e.g.
`Archive/Verizon`) and its own saved progress.

## If it stops

Everything is saved as it goes. Closing the window, a reboot, losing Wi-Fi or hitting
Gmail's limit are all fine. Start it again with:

```
python3 gmail_archive.py copy --until-done                 # the default job
python3 gmail_archive.py copy --job verizon --until-done   # a named job
python3 gmail_archive.py status                            # list jobs and progress
```

## When it's done: check, then delete

```
python3 gmail_archive.py verify            # add --job NAME for a named job
```

If anything is missing, it says so and tells you **not** to delete yet. When everything
checks out, it prints the exact steps and the exact Gmail search to use. In short:

1. In your main account: **Settings → See all settings → General → Conversation view: off.**
   This step is important. With conversation view on, deleting an old conversation also
   deletes its newer replies, and those weren't copied.
2. Search for what `verify` tells you (e.g. `before:2015/12/31`), select all, then
   **"Select all conversations that match this search"**, then **Delete**.
3. Wait a few days, have a look around the archive account, then empty Trash. The space
   only comes back once Trash is emptied.

## Running it on a server

If you have a computer that's always on, add a daily scheduled job instead of
`--until-done`. Give it the passwords through environment variables:

```
GMAIL_SRC_APP_PASSWORD=xxxx GMAIL_DEST_APP_PASSWORD=yyyy \
  python3 gmail_archive.py copy --no-scan >> gmail_archive.log 2>&1
```

Run `plan` and one `copy` by hand first. `--no-scan` makes the daily run skip
re-reading your whole mailbox. On a Mac you can store the passwords in the Keychain
instead (`security add-generic-password -s gmail_archive -a you@gmail.com -w`, which
asks for the password). Saved progress lives in `~/.gmail-archive/`; set
`GMAIL_ARCHIVE_HOME` to put it somewhere else.

### Why 450 MB a day

Google limits how much mail can be uploaded over IMAP. Its
[Gmail bandwidth limits](https://knowledge.workspace.google.com/admin/gmail/gmail-bandwidth-limits)
page gives 500 MB a day for Google Workspace accounts. Google doesn't publish a figure for
personal Gmail accounts, so the tool assumes the same limit and stays under it. Going over
makes Google temporarily stop uploads to the account, and the same page advises against
uploading mail in bulk over IMAP. So don't raise `--max-mb` above the default. If Gmail
stops uploads sooner, `copy` notices, waits, and carries on the next day.

## Using it with Claude

This folder is also a [Claude Code](https://claude.com/claude-code) plugin. Claude
walks you through the whole thing, reads the output for you, and tells you when it's
safe to delete:

```
/plugin marketplace add <github-user>/gmail-archive
/plugin install gmail-archive@gmail-archive
```

Then just say "help me move my old Gmail to an archive account". You type your app
passwords into the terminal yourself, never into the chat.

## Good to know

- **Duplicates:** if the same email reached you twice (mailing lists and forwarding
  often do this), Gmail keeps one copy in the archive. `verify` counts these and
  reports them as normal.
- **"Missing" messages** were deleted from your main account after the scan, so
  deleting can't lose them.
- **The archive account is just a Gmail account.** Sign in to it to search old mail. You can
  also add it to your phone or forward from it.
- **App passwords:** Google has been tightening third-party access for years. If it
  ever stops offering app passwords, this tool will stop working. Mail already moved is
  unaffected.
- **Privacy:** the tool talks only to Gmail, over an encrypted connection. Passwords are
  never saved to disk; progress files hold message IDs, dates, sizes and labels, but no
  message contents.

## Tests

```
python3 -m unittest discover tests
```

They run against a small fake Gmail server, so no accounts are needed.

## License

MIT. See [LICENSE](LICENSE).
