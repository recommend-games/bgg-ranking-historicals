# BGG ranking historicals

Historical snapshots of the [BoardGameGeek](https://boardgamegeek.com/) board game rankings, from October 2016 until today. The repo has two kinds of data:

- **Scraped snapshots** (top level, and `partial/`): the ranked games, scraped from BGG's browse pages, usually at least once a day since 2016-10-12.
- **BGG data dumps** (`dumps/`): BGG's own daily exports since 2024-09-19, with every game and the genre ranks.

## Scraped snapshots

The CSV files at the top level are snapshots of BGG's ranked games, one file per scrape. As of 2026-12-05 there are 4,566 of them.

### Sources

- **Upstream:** Michael Alexander's scraper ([beefsack/bgg-ranked-csv](https://github.com/beefsack/bgg-ranked-csv)) commits a snapshot every day to [beefsack/bgg-ranking-historicals](https://github.com/beefsack/bgg-ranking-historicals). Upstream names its files `YYYY-MM-DD.csv`; it's merged into this repo regularly, and the files are then renamed (see `rename.py` below).
- **Recommend.Games:** from 2023-02-21 to 2026-03-06, additional snapshots were added directly to this repo.

### Contents

All snapshots have the same columns:

```
ID,Name,Year,Rank,Average,Bayes average,Users rated,URL,Thumbnail
```

- Only **ranked** games are included.
- `Average` is rounded to 2 decimals, `Bayes average` to 3.
- `URL` is the path on BGG, e.g. `/boardgame/224517/brass-birmingham`.

### File names

Files are named `YYYY-MM-DDTHH-MM-SS.csv` after the time of the scrape in UTC, so they sort chronologically.

### Gaps, partial and stale snapshots

- **Gaps:** not every day has a snapshot. The BGG data dumps cover some of these days.
- **Partial snapshots** (`partial/`, 415 files): files with noticeably fewer rows than earlier snapshots, e.g. from a scrape that stopped early. They still hold valid rows, just not all of them.
- **Stale snapshots:** sometimes the scraper saved the same data on several days, or upstream filled missing days with copies of the last working snapshot. Identical copies are removed. For example, the snapshots from 2026-02-16 to 2026-03-03 were byte-identical copies of 16 February, so they're gone; the data dumps cover those days.

### Maintenance scripts

Both are [uv](https://docs.astral.sh/uv/) scripts, so they install their own dependencies. Use `-n` for a dry run.

- **`rename.py`** renames upstream's `YYYY-MM-DD.csv` files to `YYYY-MM-DDTHH-MM-SS.csv`, using the time of the first commit of each file, and commits each rename. By default it skips files whose date doesn't match that commit's date; `-S` turns that off.
- **`remove.py`** moves files with fewer than 98% of the rows of the largest earlier file to `partial/` (`-t` sets the tolerance, `-r` deletes them instead; files without data rows are always deleted), and with `-d` removes files identical to the previous one. It doesn't commit anything.

## BGG data dumps (`dumps/`)

`dumps/` holds the official [BoardGameGeek data dumps](https://boardgamegeek.com/data_dumps/bg_ranks), collected daily by [board-game-scraper](https://gitlab.com/recommend.games/board-game-scraper). Each file is the dump's `boardgames_ranks.csv`, unchanged.

### Contents

The dumps use BGG's own columns:

```
id,name,yearpublished,rank,bayesaverage,average,usersrated,is_expansion,abstracts_rank,cgs_rank,childrensgames_rank,familygames_rank,partygames_rank,strategygames_rank,thematic_rank,wargames_rank
```

Compared to the scraped snapshots, they have:

- **every game**, not just the ranked ones: unranked games have `rank` 0, and expansions are marked by `is_expansion`;
- **genre ranks** for abstracts, customizable games (`cgs`), children's games, family games, party games, strategy games, thematic games and wargames (empty if a game isn't ranked in that genre);
- **more precise averages** (5 decimals);
- but **no `URL` or `Thumbnail`**.

### File names

Files are named after the time of the export in UTC, in the same format as the scraped snapshots, so both sort together. The time is a best effort, see `dumps.py` below.

### Gaps

As of 2026-12-05, `dumps/` covers 705 of the 808 days since 2024-09-19. Most gaps are from 2026, when the dumps weren't downloaded every day. The dumps from 2026-04-27 and 2026-09-02 were downloaded but corrupt, and are lost.

### Adding dumps: `dumps.py`

`dumps.py` copies dumps to `dumps/` and commits each new file separately.

```bash
./dumps.py -c -s   # check the source files for corruption and file name problems
./dumps.py -n -s   # dry run: show which files would be added
./dumps.py -s      # add and commit new dumps
./dumps.py -s -D   # also delete source files whose content is committed
```

By default it reads `../board-game-scraper/feeds/bgg_dump/` next to the main checkout of this repo. It also accepts other files or directories as arguments. It reads zip files and plain CSV files:

- **Zips:** the export time is taken from the zip entry (BGG local time, `America/Chicago`), converted to UTC, and checked against the date in the file name, e.g. `boardgames_ranks_2026-12-04.zip`. A mismatch logs a warning; with `-s`/`--strict` the run fails before anything is written.
- **Plain CSVs** have no export time. They're dated by their file name at midnight BGG time, and skipped if their name has no date.

Dumps whose content is already in `dumps/` are skipped, whatever their name, so duplicate downloads like `… (2).zip` are only added once. Corrupt files are skipped and reported at the end.

| Option | Effect |
| --- | --- |
| `-n`, `--dry-run` | Only print the files that would be added (and log what `-D` would delete) |
| `-c`, `--check` | Only test the source files, print the broken ones, exit with 1 if there are any; never writes |
| `-s`, `--strict` | Fail on missing or mismatched dates in file names |
| `-D`, `--delete-sources` | Delete source files once all their CSVs are committed, i.e. in `HEAD` under `dumps/` |
| `-C`, `--no-commit` | Write the files, but don't commit them |
| `-o`, `--out-dir` | Output directory (default: `dumps/`) |
| `-r`, `--repo` | Repo to commit to (default: the one `dumps.py` lives in) |
| `-v`, `--verbose` | More logging |

The script refuses to commit while anything is staged. Its commits are made through GitPython and aren't GPG-signed, even if `commit.gpgsign` is set.
