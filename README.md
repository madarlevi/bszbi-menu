# bszbi-menu

A small program that copies the weekly menu of the Balatonfüredi Szent Benedek Iskola (BSZBI) from its
published PDF into a [KoliKaja](https://github.com/madarlevi/kolikaja) server.

It does one thing. Every time it starts it:

1. downloads <https://bszbi.hu/wp-content/uploads/heti_etlap/hetietlap.pdf> and parses it,
2. reads back the menus the server already has for those dates,
3. submits **only** the menus that are missing or different (via the
   [menu import API](https://github.com/madarlevi/kolikaja/blob/main/docs/integration/menu-api.md)),
4. reads the server back again and checks that what it sent is really there.

If everything is already correct it sends nothing, so it is safe to run as often as you like (for example hourly).

## Requirements

- Python 3.10 or newer
- A KoliKaja server, the dormitory ID, and an API key with the `menus:write` scope
  (an administrator creates it under **Kezelés → API-kulcsok**)

## Install

```sh
git clone https://github.com/madarlevi/bszbi-menu.git
cd bszbi-menu
```

With [uv](https://docs.astral.sh/uv/) (recommended), nothing else to install: `uv run` creates the environment and
fetches the dependency (`pdfplumber`) on first use. The dependencies are declared both in `pyproject.toml` and as
inline script metadata at the top of `bszbi_menu.py`. To create a persistent `.venv` up front, run `uv sync`.

With pip:

```sh
pip install -r requirements.txt
```

## Configure

Copy `.env.example` to `.env` (next to `bszbi_menu.py`) and fill it in. Real environment variables take precedence over `.env`.

| Variable | Required | Default | Meaning |
|----------|----------|---------|---------|
| `KOLIKAJA_BASE` | yes | | Server address, e.g. `https://menza.example.org` |
| `KOLIKAJA_DORMITORY_ID` | yes | | Dormitory UUID |
| `KOLIKAJA_API_KEY` | yes | | `kk_…` key with `menus:write`. Keep it secret; `.env` is git-ignored. |
| `BSZBI_PDF_URL` | no | the school's URL | PDF to read |
| `MENU_STATUS` | no | `published` | `draft` makes the menus visible to moderators/admins only (good for a first test) |
| `COMBINE` | no | `false` | Master switch. `true` = combine the `COMBINE_COLUMNS`; `false` = nothing is combined and `COMBINE_COLUMNS` is not even read |
| `COMBINE_COLUMNS` | no | `Reggeli` | PDF columns sent as **one** meal each (dishes joined with `, `, allergens united). Empty = every dish separate |
| `PERIOD_MAP` | no | see below | Which API meal period each PDF column goes to |

## Run

```sh
uv run bszbi_menu.py                 # sync
uv run bszbi_menu.py --dry-run -v    # parse and compare only, print every meal, send nothing
uv run bszbi_menu.py --pdf my.pdf    # use a local file or another URL instead
```

Without uv, use `python bszbi_menu.py ...` (after `pip install -r requirements.txt`) instead.

Example output:

```
Reading https://bszbi.hu/wp-content/uploads/heti_etlap/hetietlap.pdf
Étlap 2026. november 23 - 2026. november 27: 15 menus, 59 meals
  new    2026-11-23 breakfast
  differs 2026-11-24 lunch
  2026-11-23 breakfast: created (+6 ~0 -0)
  2026-11-24 lunch: updated (+1 ~3 -1)
Done: 2 menus submitted and verified.
```

Exit codes: `0` success or already up to date, `1` error (bad key, network, server rejected the data, or the
read-back check failed), `2` nothing could be parsed from the PDF.

### Running it on a schedule

Windows (Task Scheduler, every hour):

```powershell
schtasks /Create /SC HOURLY /TN "bszbi-menu" /TR "uv run C:\path\to\bszbi-menu\bszbi_menu.py"
```

Linux/macOS (cron):

```
0 * * * *  cd /path/to/bszbi-menu && uv run bszbi_menu.py >> sync.log 2>&1
```

Task Scheduler and cron often have a minimal `PATH`; if `uv` is not found, use its full path (`where uv` / `which uv`).
With pip, replace `uv run` with `python` / `python3`.

## How the PDF is mapped to the API

The PDF is a table: one row per day, columns Reggeli, Tízórai, Ebéd, Uzsonna, Vacsora.

| PDF | API |
|-----|-----|
| row date | `menu_date` |
| column | `meal_period` through `PERIOD_MAP`, and the column name is also the meal `category` |
| dish names (large type, separated by commas) | `meals[].name` |
| small superscript numbers after a dish | `meals[].allergens` |
| the calories/nutrition block | ignored |

**Periods.** The API only knows `breakfast`, `lunch`, `dinner` and `all_day`, while the PDF has two snacks. The default is

```
PERIOD_MAP=Reggeli=breakfast,Tízórai=breakfast,Ebéd=lunch,Uzsonna=dinner,Vacsora=dinner
```

Because the PDF column is stored as the meal category, snacks remain distinguishable. Several columns may map to the same period; they are merged into one menu.

**Allergens.** The numbers follow the legend printed at the bottom of the PDF, which differs from the EU order, so they are translated:

| PDF | code | PDF | code |
|-----|------|-----|------|
| 1 | `gluten` | 8 | `tree_nuts` |
| 2 | `crustaceans` | 9 | `celery` |
| 3 | `eggs` | 10 | `mustard` |
| 4 | `fish` | 11 | `sesame` |
| 5 | `peanuts` | 12 | `sulphites` |
| 6 | `soybeans` | 13 | `molluscs` |
| 7 | `milk` | 14 | `lupin` |

A dish with no numbers is sent as `allergens: []` ("declared free of the 14 groups"), because the kitchen's PDF lists allergens wherever they apply. An unknown number aborts the run instead of guessing.

**Combined columns.** Off by default (`COMBINE=false`): every dish is its own meal. With `COMBINE=true` the columns listed in `COMBINE_COLUMNS` (default `Reggeli`) are each sent as a single meal, e.g. `Szalámi csemege, Zsemle, Uborka, Minimargarin, Tej`, with the union of the allergens, so it can be rated and sold as one item instead of five. With `COMBINE=false`, `COMBINE_COLUMNS` is not read at all. Names longer than 150 characters are cut with `…`.

**Duplicate names.** The API requires unique names within a menu (case-insensitive). If the same name occurs twice in one menu, e.g. "Tej" at breakfast and as a snack, the later one becomes `Tej (Tízórai)`.

**PDF quirks handled:** `ő`/`ű` encoded as `õ`/`û`, hyphenated line breaks whose hyphen glyph is missing (`Fokhagymakré-` / `mleves`), stray oversized space characters.

## What "only if missing or inaccurate" means

A menu (date + period) is submitted when it does not exist on the server, or when its status, title, note or its set of meals differs. Meals are compared by name (case-insensitive), category, allergens, description and allergen note; order is ignored. Menus on the server for days that are not in the PDF are never touched.

Note that the import replaces a menu's whole meal list, so a changed menu is sent complete. Meals whose name did not change keep their ratings, photos and comments (see the API's section 3). If the school renames a dish in the PDF, the server sees it as a new dish.

## Troubleshooting

| Message | Cause |
|---------|-------|
| `401 unauthenticated` | Wrong, expired or revoked key |
| `403 forbidden` | Key lacks `menus:write` |
| `404 not_found` | Wrong `KOLIKAJA_DORMITORY_ID`, or key belongs to another dormitory |
| `422 validation_failed …` | The server rejected the data; the field path is in the message |
| `No menus found in the PDF` (exit 2) | The school changed the PDF layout; the parser needs an update |
| `unknown allergen number` | The school added a number not in the 14-item legend |
| `WARNING: server data still differs after import` | Something changed the menus meanwhile, or the server normalises data differently; run again with `-v` and compare |

## Limits

- The parser is tailored to the layout generated by "MealPlanner / Tex and Co Network Kft." that the school uses today. A redesign of the PDF can break it; it fails loudly rather than sending wrong data when it finds no menus, but cannot detect every subtle misreading. Use `--dry-run -v` to inspect.
- Dishes are split at commas as printed in the PDF. If the PDF writes one dish with a comma inside, it is parsed as two.
- It syncs whatever week the PDF currently contains and keeps no history.

## Data and licensing

The menu content belongs to the school and its caterer. This repository contains only the sync program, not the PDF. Allergen data is passed on exactly as published; the KoliKaja app already tells members to verify it with the kitchen.
