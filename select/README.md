# select

Which jobs a pull request reaches, from a table kept in the calling
repository. In doubt, every job is due.

It is a composite action, so it runs on the caller's own runner, whoever owns
the repository. It needs `git` and bash 3.2 or later; `jq` is not needed. The
checkout must hold the whole history (`fetch-depth: 0`).

## Use

`.github/select`:

```text
# job    patterns
go       **/*.go  go.mod  go.sum
web      web/**   package.json
shell    scripts/*.sh
lint     *        **/*.md      # always due; also claims the Markdown files
```

```yaml
jobs:
  select:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    outputs:
      jobs: ${{ steps.select.outputs.jobs }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - id: select
        uses: kodflow/post-commit/select@<full sha>  # <date>
        with:
          table: .github/select
  go:
    needs: select
    if: contains(fromJSON(needs.select.outputs.jobs), 'go')
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - run: "true"
```

A summary job must be red when `select` failed: a job skipped because its need
failed otherwise counts as green for GitHub.

## Interface

| Input | Default | Meaning |
|---|---|---|
| `table` | required | Path of the table from the repository root. A regular file committed at `HEAD`, not a link. |
| `base` | the pull request's base commit | The commit the changes are compared with. |

| Output | Meaning |
|---|---|
| `jobs` | JSON array of the job names due, in the table's order. `[]` when none is. |
| `all` | `true` when every job is due because the selection is in doubt. |
| `reason` | One line. Unusual characters of a file name show as `?`. |

The changes are those between the merge base of `base` and `HEAD`, and `HEAD`.
A deleted file counts; a rename counts both names.

## When every job is due

- a changed path matches no line of the table;
- the table itself changed;
- the event is not `pull_request` (`pull_request_target` included: it checks
  out the base branch, where nothing differs);
- the base is missing or cannot be read, there is no merge base or more than
  one, or `HEAD` holds nothing the base lacks;
- the clone is shallow and the merge base cannot be found;
- the table has an error. The step then **fails**, with the line in the
  message, `all` is `true` and `jobs` is empty.

A change of the toolchain or of a lock file must run everything: leave those
files out of the table and they are unknown paths. A pattern broad enough to
match them (`**`, `*.json`) claims them.

## Table

One line per job: `<job> <pattern> [<pattern>…]`, separated by spaces or tabs.
A job name is a GitHub job id (`[A-Za-z_][A-Za-z0-9_-]*`). A job may have
several lines. A word that starts with `#` opens a comment.

The pattern `*`, alone, means **always**: the job is due on every run. It
claims no path, so it never hides an unknown one. A path that only the always
job cares about goes on its line too (`lint * **/*.md`).

## Patterns

Close to `.gitignore`, matched against the whole path from the repository root,
case-sensitive.

| Syntax | Matches |
|---|---|
| `*` inside a pattern | any run of characters except `/` |
| `?` | one byte except `/` (a non-ASCII letter is several bytes) |
| `**/` at the start | any number of directories, none included |
| `/**/` in the middle | any number of directories, none included |
| `/**` at the end | everything below, not the name itself |
| `dir/` | the same as `dir/**` |
| no `/` before the end (`*.go`, `go.mod`, `docs/`) | at any depth |
| a `/` at the start or in the middle (`/go.mod`, `web/*.js`) | from the root only |

Two differences from `.gitignore`: a pattern that names a directory does not
match what is inside it (write `web/**`, not `web`), and `!`, `[…]`, `{…}` and
backslashes are errors. A space in a name is written `?`.

## Tests

`bash tests/select_test.sh`, on real temporary repositories; `tests/run.sh`
calls it. `SELECT_BASH=/bin/bash` runs the script under another bash.
