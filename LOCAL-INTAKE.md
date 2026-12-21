# Local recording inbox

This opt-in screen uses the Sorter configuration and project catalog. It reads selected local exports. It never contacts a provider. The original scheduled sorter is separate. Leave that process off for this profile.

Use Python 3.11 or newer with the Sorter requirements and the Recording Command Center source at 81f4b46 and its dependencies on PYTHONPATH. Point a test copy of config.example.toml to your disposable inbox, review folder, state folder, and catalog. Give each code one unique folder. Run from the Sorter root.

    python -m plaud_sorter.review --config test-config.toml --db test-profile/import.sqlite

Create the test-profile directory first. Open the printed loopback address on this computer. Close with Ctrl+C. Use a private, separate database and state folder for each profile. Do not point at a working library or restart a running portal.

1. Select one recording, one transcript, or a pair. Check both filenames and the suggested project. Matching uses the literal project code, title and aliases found locally. Similar names, missing folders and multiple matches need review. The tool cannot establish that two selected files describe the same event.
2. Confirm the destination. A verified copy goes to the configured project subfolder. Publication requires a local volume supporting hard links within that folder. An unsupported filesystem leaves a retry item. Original exports remain untouched.
3. Audio is registered by hash in RCC. A paired transcript becomes a single untimed search segment. Document formatting stays in the copied original. A transcript without audio remains a project file. Conflicting text is never substituted for existing segments.
4. If a lock, interrupted transfer or permission prevents completion, correct the cause and retry the same destination. Any differing destination or existing content needs manual reconciliation. A new selection with identical content reopens its existing queue item.

Audio limit 256 MiB. Transcript limit 16 MiB. Keep the private SQLite queue and exports local. This tool does not download cloud recordings or transcribe audio.

Run python -m pytest -q with RCC available. A skipped integration file means RCC was absent and the intake remains unverified.
