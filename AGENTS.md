# Working on House Audio Server

John owns this whole-house music system. He describes what he needs, installs on the Pi, flashes devices, and reports what he hears. The assistant writes the code and keeps the record straight. These rules apply to any AI coding assistant.

The authoritative "what is installed" block is at the top of [README.md](README.md). Update it only after John reports an install.

## Do

- Start from `main`. Use a `feature/`, `fix/`, or `release/` branch. Source-only work is normal.
- When John describes a need or a bug, write a GitHub issue. Keep three layers separate: proven in source or CI, installed on the Pi, and owner-confirmed in the room. Issues [#9](https://github.com/oolah10293/house-audio-server/issues/9), [#10](https://github.com/oolah10293/house-audio-server/issues/10), and [#21](https://github.com/oolah10293/house-audio-server/issues/21) are the pattern.
- Open a pull request as a proposal, not as something installed or proven in the room. The description should be something John can skim in a couple of minutes. He authorizes the merge. Do not merge your own PRs. Use [.github/pull_request_template.md](.github/pull_request_template.md).
- Let CI run. [.github/workflows/test.yml](.github/workflows/test.yml) runs syntax, installer shell checks, Python tests, and browser checks on pull requests.
- After John reports a result, record it in the issue, the README, and the release note, with the exact version and commit SHA, and say which of the three layers it belongs to.
- Before changing session or playback behavior, read [docs/SESSION_BEHAVIOR.md](docs/SESSION_BEHAVIOR.md) and [docs/MAIN_BASELINE_2026-11-20.md](docs/MAIN_BASELINE_2026-11-20.md). Release notes are `docs/RELEASE_*.md`. Closing issues is [docs/ISSUE_CLOSEOUT.md](docs/ISSUE_CLOSEOUT.md). The HTTP API is [docs/API.md](docs/API.md).

## Don't

- Do not build a package, flash a device, or install on the Pi unless John gives an explicit yes for that step. Packaging is [.github/workflows/deliver-cd-files.yml](.github/workflows/deliver-cd-files.yml). It runs only by hand, only on `main`, and only if the dispatch input is `AUTHORIZE_SERVER_PACKAGE`. A pull request must never create a package.
- Do not say the Pi is updated, or that something works in the room, unless John reported it. A merged pull request and a green CI run are not an install and are not a listening test.
- Do not change the server-to-ESP32 protocol or the HTTP API contract quietly. Say it loudly in the issue and the pull request. The sibling repo [oolah10293/house-audio-esp32](https://github.com/oolah10293/house-audio-esp32) has to stay compatible.
- Do not put the word `test` in a ZIP name, an installer name, or a version label. Say tested or untested in the notes.
- Do not close an issue because CI passed. See [docs/ISSUE_CLOSEOUT.md](docs/ISSUE_CLOSEOUT.md).
