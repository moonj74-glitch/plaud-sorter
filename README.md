# Plaud Sorter

Plaud Sorter reads the transcripts and summaries you export from Plaud, has Claude decide which book each recording belongs to, and copies it into that book's folder. Recordings Claude isn't sure about wait in a review list for you to decide.

It runs in the background on the Claude API, using your monthly API credits. It opens no windows and never touches your mouse, keyboard or browser.

**It only copies.** It never moves, renames, edits or deletes a recording in your export folder, and it never overwrites a file in a book folder. If a different file with the same name is already there, the copy gets a name like `walk (copy 2).txt`.

## What it does on each run

1. Looks in your `inbox` folder for `.txt`, `.md`, `.docx`, `.pdf` and `.srt` files.
2. Skips any recording it has already handled (it remembers each file by its contents).
3. Sends each new one to Claude, which picks a book code (or `NONE`), says how sure it is, and why.
4. If Claude is sure enough (0.8 or more by default) and that book has a folder, the file is copied into `<book folder>\Plaud Recordings\`.
5. Everything else goes on the review list: `REVIEW-QUEUE.md` and `review_queue.csv` in your review folder.
6. Every result is recorded in `filing_log.csv`.

## Set up (once)

You need Python 3.11 or newer.

```
cd C:\Tools
git clone https://github.com/moonj74-glitch/plaud-sorter.git
cd plaud-sorter
py -m pip install .
copy config.example.toml config.toml
notepad config.toml
```

In `config.toml`, set:

- `inbox`: the folder you export Plaud files into
- `review_folder`: where the review list and filing log go
- `book_roots`: folders that hold one subfolder per book (your iCloud Drive books folder, Dropbox "Moon Book"). A subfolder is matched to a book when its name is the book's title, its code, or one of its aliases in `books.toml`.

To point a book at a folder by hand, add a `folder` line to that book in `books.toml`; it wins over the automatic match. Check the result with:

```
py -m plaud_sorter --config config.toml --show-books
```

Books with no folder still get recognized; their recordings go to the review list with the note "no folder set".

### Your API key

Put the key in its own environment variable, so it can't get mixed up with Claude Code:

```
setx BACKGROUND_ANTHROPIC_API_KEY "sk-ant-..."
```

Close and reopen the terminal afterwards. The program reads `BACKGROUND_ANTHROPIC_API_KEY` first, then `ANTHROPIC_API_KEY`, then an `ant auth login` sign-in. Don't set `ANTHROPIC_API_KEY` for the whole PC: Claude Code also reads that name and would start billing your API credits instead of your Claude plan.

## Run it

```
py -m plaud_sorter --config config.toml --dry-run        # what would be sent and roughly what it costs; no API calls
py -m plaud_sorter --config config.toml                  # sort new recordings
py -m plaud_sorter --config config.toml --apply-review   # file the ones you approved by hand
py -m plaud_sorter --config config.toml --usage          # this month's spend so far
```

### Working through the review list

Open `review_queue.csv` in Excel. For each recording you want filed, type the book code in the `approved_code` column (or `NONE` to leave it where it is). Save, then run `--apply-review`. Those rows are copied and marked done; blank rows stay on the list.

## Run it in the background on a schedule

`pythonw.exe` runs Python with no window. This creates a task that runs every hour:

```
schtasks /Create /TN "Plaud Sorter" /SC HOURLY /TR "\"%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe\" -m plaud_sorter --config \"C:\Tools\plaud-sorter\config.toml\""
```

Change the `pythonw.exe` path to match your Python (`where pythonw` shows it). Two runs never overlap.

## Spending caps

In `config.toml`, under `[limits]`: `monthly_cap_usd`, `per_run_cap_usd`, and optional `max_files_per_run`. It estimates each call first and won't start one that could pass a cap. Every call's real cost goes into `_state/usage.jsonl`, which the monthly total is counted from.

The model and effort are set under `[claude]` (Claude Opus 5.5 at medium effort by default; $4 in, $20 out per million tokens). Very long transcripts (over 200,000 characters) are sent as their start, middle and end.

If a request is declined by Claude's safety checks, the API retries it once on a fallback model in the same call; if it is still declined, the recording is marked declined and tried again only with `--retry-failed`. Network and overload errors are retried on the next run, up to 3 times. A wrong or missing API key, or an empty credit balance, stops the run without marking any file.

## The recording inbox

To bring in, check and file exports from a page on this computer, with no AI calls, see [LOCAL-INTAKE.md](LOCAL-INTAKE.md).

## Tests

```
py -m pip install pytest
py -m pytest
```

The tests never call the real API.
