# APIWeave

APIWeave is a Python terminal tool that follows links in API responses and displays
a Pokémon's evolution family as a tree.

## Assignment and status

APIWeave is for Laboration 1, **Bygg ett verktyg som löser ett flerstegs-API**, in
Programming for Penetration Testers. It demonstrates automated sequential API
requests, query parameters, JSON parsing, the reuse of response data, and
structured functions with `try`/`except` error handling.

The current implementation uses [PokéAPI](https://pokeapi.co/v2) for development.
The instructor's replacement school API address and documentation are pending.
This project does not yet retrieve or display the original assignment's flag.

## Setup on Linux

You need Git, Python 3.10 or later with `venv` and pip, and an internet connection
for installation and the first API run. While the GitHub repository is private,
you also need access to it and must authenticate with GitHub to clone it.

```bash
git clone https://github.com/Jontelicious/apiweave.git
cd apiweave
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

In a new shell, run `source .venv/bin/activate` again from the repository directory.

## Usage

```bash
python apiweave.py
python apiweave.py --limit 2 --offset 3
python apiweave.py --export-json result.json
python apiweave.py --help
```

- `--limit N`: request a page of 1–20 species. Defaults to `1`.
- `--offset N`: start at this zero-based position in the species list. Defaults to
  `0`. The program follows the **first** species on the requested page.
- `--export-json FILE`: save the result to a new JSON file after a successful
  run. The usual terminal result still appears.
- `-h`, `--help`: show the banner, usage, and defaults without contacting PokéAPI.

The program uses a Lavender accent on true-colour terminals. Set `NO_COLOR=1` to
disable colour manually. Redirected streams are plain text. The banner and
progress go to stderr during a run; the result goes to stdout. Exit status is `0`
for success or help, `1` for workflow or export errors, and `2` for invalid
arguments.

The export contains `species` (the selected species) and `evolution` (a tree
whose nodes have `name` and `evolves_to` fields). It excludes raw API responses
and terminal messages. Choose a new filename with no trailing slash in an
existing directory on a filesystem that supports hard links. Existing files
are never overwritten. If temporary file cleanup fails after the report is
saved, APIWeave prints a warning and exits successfully. Without
`--export-json`, APIWeave saves no report.

### Example output

Captured from `python apiweave.py` with an empty local cache:

```text
    .----------------------------------------------------.
  o | APIWeave v0.1.0 / Multistep API automation         | o
  o |----------------------------------------------------| o
  o | ADDR   HEX                        ASCII            | o
  o | 0000   41 50 49 57 65 61 76 65     APIWeave        | o
  o | 0008   47 45 54 3e 4a 53 4f 4e     GET>JSON        | o
  o | 0010   55 52 4c 3e 4e 45 58 54     URL>NEXT        | o
    '---v---v---v---v---v---v---v---v---v---v---v---v---v'

[INFO] PokéAPI species evolution | limit=1 offset=0
[1/3] Loading species list...
[ OK ] Selected bulbasaur (HTTP)
[2/3] Loading species details...
[ OK ] Found evolution-chain URL for bulbasaur (HTTP)
[3/3] Loading evolution chain...
[ OK ] Parsed evolution tree (HTTP)

RESULT | Evolution family for bulbasaur
bulbasaur
`-- ivysaur
    `-- venusaur
```

## How the requests depend on each other

1. Request `https://pokeapi.co/api/v2/pokemon-species/` with `limit` and `offset`.
   Read the resource URL from `results[0].url`.
2. Request that species URL. Check that the response names the selected species,
   then read `evolution_chain.url`.
3. Request that evolution-chain URL. Traverse `chain` and each node's `evolves_to`
   list to build the family tree. Check that it contains the selected species.

PokéAPI requests do not use `.netrc` credentials. Requests still honours
environment proxy and CA bundle settings.

APIWeave saves validated responses by request URL, including query parameters.
It reuses them for 24 hours to follow PokéAPI's fair-use policy. Cache files live
in `$XDG_CACHE_HOME/apiweave` if `XDG_CACHE_HOME` is an absolute path, or in
`~/.cache/apiweave` otherwise. Each stage reports `(HTTP)` or `(cache)`.
Mismatched details or chains are rejected before they are saved. If a cached
response fails validation, APIWeave fetches a fresh copy.

## Troubleshooting

- **Cannot create the virtual environment:** Check `python3 --version` and make
  sure your distribution's `venv` support is installed (`python3-venv` on Linux Mint).
- **`No module named 'requests'`:** Activate `.venv`, then rerun
  `python -m pip install -r requirements.txt`.
- **No species found:** Try a smaller `--offset`, such as `0`.
- **Timeout, connection error, incomplete response, or HTTP error:** Check the
  failed stage, verify your connection, and try again when PokéAPI is reachable.
- **Cache warning:** Check that your cache directory is writable. APIWeave still
  displays the result if it can fetch the data.
