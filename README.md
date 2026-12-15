# BAGFD

Blue Archive Game Files Downloader — inspired by / based on [BA-AD](https://github.com/Deathemonic/BA-AD).

This checkout supports five server/platform targets:

| Server | Device platform | Composite storage target |
|---|---|---|
| Global | Android | `global-android` |
| Global | iOS | `global-ios` |
| Japan | Android | `japan-android` |
| Japan | iOS | `japan-ios` |
| Japan | Windows | `japan-windows` |

Global Windows is unsupported. These iOS and split-selector examples describe this checkout and may not yet be available from the published `main` branch.

## Install

```bash
uv add git+https://github.com/com55/BAGFD@main
```

## CLI

New commands use separate server and device-platform selectors:

```text
bagfd query SERVER PLATFORM PATTERN [flags]
bagfd download SERVER PLATFORM PATTERN [flags]
bagfd update SERVER PLATFORM [flags]
bagfd clean SERVER PLATFORM [flags]
```

`SERVER` is `global`, `japan`, or `all` for bulk commands. `PLATFORM` is `android`, `ios`, `windows`, or `all` for bulk commands. Query and download require a concrete supported pair. `global windows` is unsupported; `all windows` selects Japan Windows.

```bash
# Refresh and search either iOS catalog
bagfd update global ios --force
bagfd query global ios 'azusa_swimsuit_spr'
bagfd query japan ios 'azusa_swimsuit_spr' --format json

# Download matching files; default output directory is ./download
bagfd download global ios 'azusa_swimsuit_spr' -o ./out
bagfd download japan ios 'azusa_swimsuit_spr' --with-path

# Bulk selectors expand over supported targets
bagfd update all all       # all five supported targets
bagfd update all ios       # both iOS targets
bagfd update japan all     # Japan Android, iOS, and Windows
bagfd update all windows   # Japan Windows only
bagfd clean global all     # Global Android and iOS
bagfd clean all all        # all five supported targets
```

Compatibility note: `bagfd update all` and `bagfd clean all` still work and now cover all five supported targets.

The old one-token composite form remains supported for the three original targets. A composite target is accepted only when no server is supplied:

```bash
bagfd update global-android --force
bagfd query global-android 'ch0230'
bagfd query japan-android '^ch\d+' --filter-method regex
bagfd download japan-windows '*.bundle' -o ./out
bagfd clean japan-android
bagfd update all
bagfd clean all
```

For query and download, patterns such as `ios`, `japan`, and `all` remain literal when they follow a legacy target. Prefix a pattern beginning with `-` with `--`, for example `bagfd query global ios -- '-azusa*'`. Options can appear before or after selectors and patterns. Old composite targets passed with an explicit server, bare platforms without a server, and unsupported server/platform pairs are rejected before the client is created. No deprecation warning is emitted for legacy calls.

For downloads, Global bundle files are fetched fresh and directly; Japan ZIP packs are cached and matching members are extracted. `--with-path` recreates each file's original directory structure under the output directory. If more than 50 files match, the CLI asks for confirmation; pass `-y`/`--yes` to skip the prompt. `--verify` controls cached-file reuse: `hash` (default; md5/crc32), `size`, or `none` (reuse if present).

**`query --format`**: `table` (default, human-readable with a count summary; Global shows `<size>  <name>`, Japan shows `<pack-size>  <pack>  <name>` grouped by pack), `name` (filenames), `url` (direct URLs for Global, deduplicated pack URLs for Japan), `path` (game-tree path for Global; bundle name for Japan), or `json` (structured records). Non-table formats emit only data.

**`query --color`** highlights matched filename text in `table` and `name` formats: `auto` (default; only on a terminal), `always`, or `never`. It also honours `NO_COLOR`. For glob patterns only literal parts are highlighted (`*ch0171*` highlights `ch0171`).

**Piping:** command results go to stdout; progress logs go to stderr. Highlight colour auto-disables when stdout is not a terminal. Use `-q`/`--quiet` (any command) to silence progress logs.

**`--filter-method`**: `auto` (default), `glob`, `regex`, `contains`, `starts_with`, or `ends_with`. Auto-detection treats `*`, `?`, and `[` as glob syntax; `^`, `$`, `\`, `+`, `|`, and `(` as regex syntax; other patterns as substring matches.

**`--match-case`**: filename matching ignores letter case by default; add this flag to require exact case (Python: `match_case=True` on `query()`, `get_latest_files()` and `download()`).

**`--data-dir`** priority: flag > `BAGFD_DATA_DIR` environment variable > `platformdirs.user_data_dir("BAGFD")` (`XDG_DATA_HOME/BAGFD` on Linux, `%LOCALAPPDATA%\BAGFD` on Windows).

## Python API

```python
from bagfd import BlueArchiveGameFilesDownloader, FileInfo, PackInfo, DownloadResult
from bagfd.enums import FilterMethod, Platform, Server, VerifyMethod

client = BlueArchiveGameFilesDownloader(data_dir=None, proxy=None)

# Split form: use keyword arguments for the pair
files = client.query(
    'azusa_swimsuit_spr', server=Server.GLOBAL, platform=Platform.IOS
)
japan_files = client.query(
    'azusa_swimsuit_spr', server='japan', platform='ios'
)

# Legacy composite form remains valid for the original three targets
old_files = client.query('ch0230', platform=Platform.GLOBAL_ANDROID)
```

Enums live in `bagfd.enums`; they are not re-exported from `bagfd`. `Server` values are `GLOBAL` and `JAPAN`. `Platform` includes the bare device values `ANDROID`, `IOS`, and `WINDOWS`, plus the retained legacy composites `GLOBAL_ANDROID`, `JAPAN_ANDROID`, and `JAPAN_WINDOWS`.

Pattern-based methods (`query`, `get_latest_files`, and `download`) require a concrete target. `download_files()` infers its target from the supplied `FileInfo` records and requires them all to share it. A bare device platform requires a server. When `server` is supplied, `platform` must be a bare device value; do not pass a composite target alongside it.

### `query` — metadata only

By default `query()` refreshes the catalog when the last check is more than
four hours old. Pass `refresh=False` to search only the stored local database:
no network, no `_ensure_fresh()`, and no change to `last_check` or other stored
state. Use that when a separate process keeps the catalog current (for example
a browser build that ships `catalog.db` into Pyodide).

```python
files = client.query(
    'azusa_swimsuit_spr', server=Server.GLOBAL, platform=Platform.IOS
)
files = client.query('ch0230', platform=Platform.GLOBAL_ANDROID)

# Non-blocking refresh: query the catalog while a due update runs in the background
files = client.query(
    'azusa_swimsuit_spr', server=Server.JAPAN, platform=Platform.IOS,
    update_background=True,
)

# Offline: read the shipped catalog only (no game-server check)
files = client.query(
    'azusa_swimsuit_spr', server=Server.GLOBAL, platform=Platform.IOS,
    refresh=False,
)
```

#### Several patterns at once

Pass a list to search for many names in one call. This reads the catalog once, which is much faster than calling `query` once per name.

```python
files = client.query(['ch0230', '*ch0231*meshes*'], platform=Platform.GLOBAL_ANDROID)

# Give each pattern its own matching rule with FileFilter
from bagfd.filter import FileFilter

files = client.query(
    [
        FileFilter('assets-_mx-characters', FilterMethod.STARTS_WITH),
        FileFilter('CH0230', match_case=True),
    ],
    platform=Platform.GLOBAL_ANDROID,
)
```

The result is one flat list in catalog order; a file matched by several patterns appears once, so match the names again if you need to know which pattern found what. A list of strings shares `filter_method` and `match_case`, and `AUTO` is detected for each string on its own. `FileFilter` objects carry their own rules, so passing a `filter_method` or `match_case=True` with them raises `ValueError`. An empty list returns `[]`.

The catalog is searched inside SQLite. Substring searches such as `*name*` still scan every file name; exact names and prefixes (`name*`) use an index.

`query` returns `list[FileInfo]`. The `platform` field retains the composite storage target (`global-ios`, for example) for both legacy and split calls. The computed `server` and `device_platform` properties return `Server` and bare `Platform` enum values. They are properties, not dataclass fields, so they do not appear in `dataclasses.asdict()` or CLI query JSON. The existing query JSON schema continues to use the composite `platform` field.

| Field | Global Android/iOS | Japan Android/iOS/Windows |
|---|---|---|
| `name` | bundle filename | bundle filename |
| `platform` | composite target | composite target |
| `server` | computed `Server.GLOBAL` | computed `Server.JAPAN` |
| `device_platform` | computed `Platform.ANDROID` or `Platform.IOS` | computed `Platform.ANDROID`, `Platform.IOS`, or `Platform.WINDOWS` |
| `path` | bundle path in the game tree | `None` |
| `url`, `hash_type`, `hash_value`, `size` | direct bundle URL and metadata | `None` (see `pack`) |
| `pack` | `None` | owning `PackInfo` |

Global files, including iOS, are downloaded directly and carry per-file metadata. Japan files, including iOS, are extracted from ZIP packs; the pack URL, CRC32, and size are held by `PackInfo`.

### `get_latest_files` — cache and return paths

Ensures that matching files exist in a cache directory, downloading missing or stale files and returning their paths. The cache preserves each file's catalog path under `cache_dir/<target>/`. Global targets use direct bundle downloads. Japan targets cache ZIP packs and extract the matching members using their paths inside the ZIP. When a Japan file is in several packs, `verify=HASH` prefers a pack already in the zip cache with the catalog size (the smallest of those); if there is none, and always with `SIZE` or `NONE`, the smallest pack is used.

For Japan, once a pack has matched its catalog hash (`verify=HASH`), the size and CRC32 of each of its files are saved beside it in `<pack>.meta.json`. While the catalog lists the same pack and the ZIP keeps the same size, later `get_latest_files` calls check only the requested files (`HASH`: size and CRC32; `SIZE`: size; `NONE`: presence) and re-extract any that fail, without hashing the whole pack. Damage elsewhere in the ZIP is noticed only when that part has to be extracted; a pack that cannot restore a requested file is deleted and downloaded again, whatever `verify` is. `download` still checks whole packs.

```python
paths = client.get_latest_files(
    'azusa_swimsuit_spr', server=Server.JAPAN, platform=Platform.IOS,
    cache_dir=None,             # default: data_dir/download_cache
    verify=VerifyMethod.HASH,   # hash (default), size, or none
    filter_method=FilterMethod.AUTO,
    workers=10,
    show_progress=False,
    max_files=50,               # None disables the count guard
)
```

You can also pass selected `FileInfo` records returned by `query()`. The target
is inferred from those records, and the current catalog is checked before using
its metadata and the normal cache. Records no longer present are skipped with a
warning; if retrieval is partial, the available paths are returned with a
warning. This form returns `list[Path]` and does not apply `max_files`.

```python
selected = client.query(
    'azusa_swimsuit_spr', server=Server.JAPAN, platform=Platform.IOS,
)
paths = client.get_latest_files(selected, verify=VerifyMethod.HASH)
```

#### Progress

Pass `on_progress` to follow a `get_latest_files` call:

```python
def show(report):
    if report.bytes_done is None:
        print(report.stage)
    else:
        print(report.stage, report.bytes_done, report.bytes_total)

paths = client.get_latest_files(
    'azusa_swimsuit_spr', server=Server.JAPAN, platform=Platform.IOS,
    on_progress=show,
)
```

| `report.stage` | meaning |
|---|---|
| `checking_catalog` | checking, and if due downloading, the catalog |
| `fetching_game_info` | Japan, now and then: downloading the file that holds the catalog's address; carries bytes, and the total can be unknown (`None`) |
| `cleaning_cache` | pruning stale cache files (can hash them) |
| `verifying` | hashing cached files or Japan packs |
| `downloading` | downloading game files or packs; carries bytes |
| `extracting` | Japan: extracting files from packs |

Stages that don't happen aren't reported, stages can repeat, and there is no
"finished" report: the call returning is the end. `bytes_done` counts what this
call has received. `bytes_total` starts as the estimate `get_download_size`
would give and can rise (a cached file turned out to be bad) or fall (a
download failed, or something was already cached); it is never below
`bytes_done`. Reports that only change numbers are at least 0.1 s apart, except
the final numbers of a download. The callback runs on the calling thread and on
worker threads, never concurrently: return quickly (a slow callback slows the
downloads), and don't call back into the client or wait for the calling thread.
Its exceptions are logged once and ignored.

#### `get_download_size` — ask before downloading

Returns how many bytes `get_latest_files` is expected to download for records
from `query()`, for example to let a user confirm first. `0` means no game file
has to be downloaded. Pass the same `cache_dir` and `verify` to both calls.

```python
selected = client.query(
    'azusa_swimsuit_spr', server=Server.JAPAN, platform=Platform.IOS,
)
size = client.get_download_size(selected)   # bytes
# ...after the user confirms
paths = client.get_latest_files(selected)
```

The number is an estimate of game-file bytes. Nothing is hashed while sizing: a
cached file or Japan pack is judged by its presence and, unless `verify` is
`NONE`, its size. For Japan the whole pack is downloaded, and each pack counts
once. The call checks the catalog when a check is due, like `get_latest_files`;
if the catalog changed, stale cache files are pruned first, which hashes cached
files and can take a while. With a custom `cache_dir`, a change picked up by
`query()` does not prune that directory, so outdated files in it can be counted
as cached. The real download can also differ if the catalog or cache changes
before you fetch, or a download fails. It does not describe `download` or
`download_files`, which always re-download Global files.

Pattern mode also accepts `list[str]`. A file is included if it matches any
pattern, and overlapping patterns do not duplicate it. `filter_method` applies
to every pattern. By default, `max_files` applies to the combined unique result;
set `max_files_scope='per_pattern'` to enforce the limit separately for each
pattern before combining them.

```python
paths = client.get_latest_files(
    ['ch0230_a.bundle', 'ch0230_b.bundle'],
    server=Server.JAPAN, platform=Platform.ANDROID,
    max_files=50, max_files_scope='per_pattern',
)
```

### `download` — deliver files into a directory

Downloads matching files into `output_dir` and returns a `DownloadResult`. A match count above `max_files` (default 50) raises `TooManyFilesError`; pass `None` to remove that guard.

```python
result = client.download(
    'azusa_swimsuit_spr', server=Server.GLOBAL, platform=Platform.IOS,
    output_dir='./download', with_path=False,
    verify=VerifyMethod.HASH, filter_method=FilterMethod.AUTO,
    workers=10, show_progress=False, max_files=50,
)
print(result.count, result.total_bytes, result.output_dir)
for path in result:
    print(path)
```

Global flat output (`with_path=False`) can overwrite files from different catalog paths when they share a basename. Use `with_path=True` to preserve their relative paths.

### `download_files` — deliver selected `FileInfo` records

Pass records returned by `query()` to download them as one batch. The supplied records are used directly without refreshing or querying the catalog again. All records must belong to the same target; `max_files` does not apply.

```python
selected = client.query('azusa_swimsuit_spr', server=Server.GLOBAL, platform=Platform.IOS)
result = client.download_files(selected, output_dir='./download', with_path=True)
```

The same Global flat-output basename collision note applies when `with_path=False`; use `with_path=True` when same-basename files from different catalog paths may be selected.

`DownloadResult` contains `files`, `output_dir`, and `total_bytes`; it supports `.count`, `len()`, and iteration.

### `update` and `clean` — bulk selectors and compatibility

`update()` and `clean()` with no arguments operate on all five supported targets. This is broader than older releases, where `all` covered three targets. The same five-target expansion applies to `platform='all'` without a server.

```python
client.update(server=Server.GLOBAL, platform=Platform.IOS)
client.update(server='all', platform='ios')
client.update(server='all', platform='windows')  # Japan Windows only
client.clean(server=Server.JAPAN, platform=Platform.IOS)
client.update()  # all five targets
client.clean()   # all five targets

# Legacy composites and lists/tuples remain supported without a server
client.update(platform=Platform.GLOBAL_ANDROID)
client.update(platform=['global-android', 'japan-android'])
client.clean(platform=('japan-android', 'japan-windows'))
```

Without `server`, bulk methods accept `all`, one legacy composite, or a list/tuple of legacy composites. Lists and tuples preserve first-seen order and remove duplicates; an empty list or tuple is a no-op. They cannot be combined with `server`, and `all` cannot appear inside a list or tuple. With `server`, use a single bare platform value. `server='all'` or `platform='all'` expands the supported matrix in its documented order. An unsupported selection such as Global Windows raises `ValueError` before catalog or cache actions.

### `get_version` — catalog version

`get_version(platform, server=...)` returns the game version of the stored catalog for one target, or `None` if no catalog has been stored yet. Like `get_revision`, it reads the stored value and does not fetch.

```python
client.update(server=Server.JAPAN, platform=Platform.ANDROID)
version = client.get_version(Platform.ANDROID, server=Server.JAPAN)  # e.g. '1.75.479435'
version = client.get_version('japan-android')  # composite form, no server
```

A same-version change such as a hotfix does not change the version; use `get_revision` to detect catalog changes.

### `get_revision` — detect catalog changes

`get_revision(platform, server=...)` takes a target in the same forms as `get_version` and returns `(hash, changed_at)`, or `None` if no catalog has been stored yet. `hash` is a sha256 fingerprint of the stored catalog; save it when you read the catalog, and a different value on a later call means the catalog changed since. This also catches same-version changes such as hotfix bundles, which `version` alone does not show. The way `hash` is computed changed together with the catalog schema, so a saved hash from an earlier release differs once after upgrading even if the content did not change.

```python
rev = client.get_revision('global-ios')
if rev is not None:
    saved_hash, changed_at = rev

# later: refresh, then compare
client.update(server=Server.GLOBAL, platform=Platform.IOS)
if client.get_revision('global-ios')[0] != saved_hash:
    ...  # catalog changed since the last read
```

Compare `hash` only; `changed_at` is when this database last saw the content change and is informational. File order and hash-letter casing do not affect the fingerprint. `clean()` removes the revision; refetching identical content later gives the same `hash`. Call `update()` (or `query()`, which refreshes when due) first, since `get_revision` reads the stored value and does not fetch.

### Option enums

All enums are `StrEnum`s, so each member compares equal to its string value. Import them from `bagfd.enums`.

| Enum | Values |
|---|---|
| `Server` | `GLOBAL` / `JAPAN` (`"global"`, `"japan"`) |
| `Platform` | `ANDROID` / `IOS` / `WINDOWS` and the three legacy composites |
| `VerifyMethod` | `HASH` / `SIZE` / `NONE` (`"hash"`, `"size"`, `"none"`) |
| `FilterMethod` | `AUTO` / `GLOB` / `REGEX` / `CONTAINS` / `STARTS_WITH` / `ENDS_WITH` |

## Storage layout

The data directory defaults to `platformdirs.user_data_dir("BAGFD")`, or can be set through `BAGFD_DATA_DIR` or the constructor's `data_dir` argument.

| Location | Holds |
|---|---|
| `data_dir/catalog.db` | file catalogs, version records and catalog revisions, keyed by composite target |
| `data_dir/zip_cache/<target>/` | cached Japan ZIP packs, including Japan iOS, each with its `<pack>.meta.json` |
| `data_dir/download_cache/<target>/<file path>` | files returned by `get_latest_files`, preserving the catalog or ZIP member path |
| `./download` (or `output_dir`) | files delivered by `download` |

The composite target directories remain in place. iOS uses `global-ios` and `japan-ios`. Files cached by older versions at the target root are not reused; a catalog refresh prunes those flat files.

Catalog tables are named after the composite target with hyphens replaced by underscores: `global_<platform>_files` holds one row per Global bundle, and `japan_<platform>_packs` with `japan_<platform>_bundles` hold Japan ZIP packs and their member names. These tables are internal; read the catalog through the client.

### Upgrading from an earlier catalog schema

A `catalog.db` written by an earlier release is rebuilt in place the first time the client opens it: the old catalog is dropped, not converted, and downloaded again when first needed (the cached Japan server address is kept). So:

- **Upgrade while the game servers are reachable.** Until the first download succeeds there is no cached catalog to fall back on, and lookups raise `ResourceUnavailableError` (`update_background=True` returns an empty result until then).
- The first refresh counts as a catalog change: cached Japan ZIP packs are re-checked and files extracted from them are cleared, and cached Global files are re-hashed.
- **Don't share one `catalog.db` between old and new releases at the same time.** Going back to an old release is possible; it and a later upgrade each rebuild the catalog again.

A catalog whose file names or paths contain a NUL character, or text that cannot be encoded as UTF-8, is treated as malformed and the cached catalog is kept.

## Acknowledgement

- [Deathemonic/BA-AD](https://github.com/Deathemonic/BA-AD) — the project this one is based on.

## Copyright

Blue Archive is a registered trademark of NAT GAMES Co., Ltd., NEXON Korea Corp., and Yostar, Inc.
This project is not affiliated with, endorsed by, or connected to NAT GAMES Co., Ltd., NEXON Korea
Corp., NEXON GAMES Co., Ltd., IODivision, Yostar, Inc., or any of their subsidiaries or affiliates.
All game assets, content, and materials are copyrighted by their respective owners and are used for
informational and educational purposes only.
