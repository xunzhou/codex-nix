# Alpha compatibility

On an upstream alpha release, Dots can dispatch **Alpha compatibility**
(`alpha-check.yml`) on `main` with the numeric version, for example
`0.181.0-alpha.20`. Sample every fifth alpha of the next series and skip
versions already checked or in progress. A maintainer can request an
additional check after a patch change. No polling service is required.

To reproduce the check locally with Python 3.11+ and Git, run

```sh
python3 scripts/alpha-check.py 0.181.0-alpha.20
```

The command fetches one upstream tag into a disposable bare repository,
checks the workspace version and the current profile's pinned crate versions,
and applies the active patches in order to a temporary Git index. It never
checks out the upstream files, invokes Cargo, changes a recipe or claims a
release. The workflow has read-only access and writes a JSON job summary.

| Exit | Meaning | Maintainer action |
| --- | --- | --- |
| 0 | Direct replay succeeded and pinned crate versions match | Wait for stable validation. |
| 1 | Patches or dependencies need attention | Inspect the first failing patch and any changed pins. |
| 2 | The check could not complete | Check tag availability, connectivity and recipe integrity. |

Each failed patch leaves the index unchanged. Later failures may depend on
an earlier failure. The stable updater can often resolve context changes
through its three-way rebase. Use the reported commit to investigate ahead
of time. Keep candidate fixes separate until stable arrives, then replay
against that exact source and run the full [patch checks](PATCHES.md).
This early warning covers neither compilation nor behavior.
