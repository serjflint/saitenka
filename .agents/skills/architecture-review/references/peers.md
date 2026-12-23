# Compare one decision at a time

Start with the user operation. Read the actual caller, implementation and a test or change
in each relevant peer. Pin the revision and path in the report. Record the guarantee, cost,
local mismatch and evidence that would favor keeping Saitenka's design. Refresh a pin when
the mechanism changes. Treat unverified or unavailable sources as open.

| Question | Starting points |
|---|---|
| Is the oracle independent? Which mismatches matter? | [impulse-desktop/svg known failures](https://github.com/impulse-desktop/svg/tree/main/tst/broken), [pg83/shitty differential audit](https://github.com/pg83/shitty/blob/HEAD/tests/DIFF.md), [SQLite testing](https://sqlite.org/testing.html) |
| What does the player actually guarantee? | [mpv client API](https://github.com/mpv-player/mpv/blob/HEAD/include/mpv/client.h), [mpvacious](https://github.com/Ajatt-Tools/mpvacious) |
| Where is configuration finalized? | [Litestar application](https://github.com/litestar-org/litestar/blob/HEAD/litestar/app.py), [SubMiner](https://github.com/ksyasuda/SubMiner), [asbplayer settings](https://github.com/asbplayer/asbplayer/tree/HEAD/common/settings) |
| What establishes entry or note identity? | [Yomitan translator](https://github.com/yomidevs/yomitan/blob/HEAD/ext/js/language/translator.js), [Anki storage](https://github.com/ankitects/anki/tree/HEAD/rslib/src/storage) |
| What owns resources or enforces a boundary? | [Zig resource management](https://ziglang.org/documentation/master/), [wemake import contracts](https://github.com/wemake-services/wemake-python-styleguide/blob/HEAD/.importlinter) |

Choose peers for contrasting mechanisms. A terminal's portable rendering oracle can inspire a
test here without settling which word a learner intended. A framework's extension requirements
may make its initialization machinery a poor trade for one desktop session.
