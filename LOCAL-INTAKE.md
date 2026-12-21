# Recording inbox

A small page on this computer for bringing in Plaud exports, checking which project each belongs to, and copying them there. It uses no internet, no AI service and no credits. It can only be opened on this computer.

It never moves, renames, changes or deletes anything. Your exports stay where they are, and a file that is already in a project folder is never replaced. A different file with the same name becomes `name (copy 2)`.

## Start it

You need Python 3.11 or newer, this program's requirements, and Recording Command Center (tested with `81f4b46`) on `PYTHONPATH`. From this folder:

    python -m plaud_sorter.review --config config.toml --db path\to\library.sqlite

Open the address it prints. Press Ctrl+C to stop it.

`--db` is a Recording Command Center library. Use a new, separate file until Jason approves using the real one. If the library is open elsewhere, filing waits as "Did not finish" and can be retried.

## What each part does

- **Bring in all new exports** reads the export folder and its subfolders. A recording and a transcript with the same name in the same folder stay together. Pressing it again never adds anything twice. Files it cannot read are listed with the reason.
- **File the clear matches** files only items marked *Suggested*: the project is named in the file, or the scheduled sorter was already sure of it, and nothing disagrees.
- **Needs your choice** shows the suggestion and the reason for it. Choose a project, or leave it unfiled. An unfiled item can be brought back. If the suggested project has since been taken out of `books.toml`, the page says so and waits for you to choose.
- **Did not finish** keeps anything that was interrupted. Finishing it reuses copies already made.
- **Wrong project?** makes checked copies in the right project. The first copies stay, because this program never deletes; the page says where they are.

## How suggestions are made

It looks for the project's code, title or other names from `books.toml`. It also reads the scheduled sorter's own record of the same transcript, so a recording that was already sorted does not need another paid call. If the two disagree, or more than one project fits, it waits for a person. It cannot tell whether two files with the same name are truly the same event.

Audio is added to the library once, by its contents. A paired transcript becomes one untimed, searchable passage; an existing transcript is never replaced. A transcript with no recording is copied to the project only.

Limits: 256 MB per recording, 16 MB per transcript, 5,000 files listed.

## Tests

`python -m pytest -q` with Recording Command Center on `PYTHONPATH`. If the inbox tests say "skipped", it was not found and the inbox has not been tested.
