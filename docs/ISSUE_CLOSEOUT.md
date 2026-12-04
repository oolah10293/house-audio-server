# Closing an issue

Issues [#9](https://github.com/oolah10293/house-audio-server/issues/9), [#10](https://github.com/oolah10293/house-audio-server/issues/10), and [#21](https://github.com/oolah10293/house-audio-server/issues/21) already separate three facts. Keep doing that:

1. Proven in source or CI. Name the commit and the CI run.
2. Installed on the Pi. Only after the owner reports the install. Name the version and commit.
3. Owner-confirmed in the room. Only what the owner reports he heard or saw.

## When to close

Close the issue when the owner confirms the behavior he asked for, or he says the request is done. The closing note should name the version and commit he confirmed, and point at the README block or release note that records it.

## When to leave it open

If that room confirmation is missing, leave the issue open and add a short comment:

`accepted / still untested`

Use a more specific line when you know which step is missing:

- `accepted in source / CI; still untested on the Pi` — merged, tests passed, not installed.
- `installed; still untested in the room` — the owner installed it, and the listening check is not done.

A green CI run is not a reason to close. Do not close an issue for the owner unless he asked. Do not edit an older issue so a source-only result reads like a room result.

Assistant rules for the rest of the workflow are in [AGENTS.md](../AGENTS.md). What is on the hardware is the block at the top of [README.md](../README.md).
