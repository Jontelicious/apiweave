# APIWeave

APIWeave is a lightweight Python terminal tool for inspecting API documentation
and working with API responses. It reads local OpenAPI documents offline and
demonstrates a live request chain by displaying a Pokémon's evolution family.

## Assignment and status

APIWeave is for Laboration 1, **Bygg ett verktyg som löser ett flerstegs-API**, in
Programming for Penetration Testers. It demonstrates automated sequential API
requests, query parameters, JSON parsing, the reuse of response data, and
structured functions with `try`/`except` error handling.

The coursework demo uses [PokéAPI](https://pokeapi.co/v2). The replacement
school API address is pending. The school workflow will use that API's Swagger
documentation. APIWeave does not yet retrieve the assignment's flag.

## Setup on Linux

You need Git and Python 3.10 or later with `venv` and pip. Installing dependencies
and fetching uncached PokéAPI data require internet access. To clone the private
repository, you need access and must authenticate with GitHub.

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
python apiweave.py --inspect
python apiweave.py --export-json result.json
python apiweave.py --help
```

- `--limit N`: request a page of 1–20 species. Defaults to `1`.
- `--offset N`: start at this zero-based position in the species list. Defaults to
  `0`. The program follows the **first** species on the requested page.
- `--inspect`: show response metadata for each PokéAPI stage.
- `--export-json FILE`: save the result to a new JSON file after a successful
  run. The usual terminal result still appears.
- `-h`, `--help`: show the banner, both modes, and defaults without network access.

The program uses a Lavender accent on true-colour terminals. Set `NO_COLOR=1` to
disable colour manually. Redirected streams are plain text. The banner and
progress go to stderr during a run; the result goes to stdout. Exit status is `0`
for success or help, `1` for workflow, export, or document errors, and `2` for
invalid arguments.

The export contains `species` (the selected species) and `evolution` (a tree
whose nodes have `name` and `evolves_to` fields). It excludes raw API responses
and terminal messages. Choose a new filename with no trailing slash in an
existing directory on a filesystem that supports hard links. Existing files
are never overwritten. If temporary file cleanup fails after the report is
saved, APIWeave prints a warning and exits successfully. Without
`--export-json`, APIWeave saves no report.

### PokéAPI example output

Example `python apiweave.py` run with an empty local cache:

```text
    .----------------------------------------------------.
  o | APIWeave v0.3.0 / API interaction toolkit          | o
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

### HTTP response inspection

Run `python apiweave.py --inspect` to show the source, HTTP method, status,
standard reason phrase, media type, duration, and decoded body size for each
completed PokéAPI request. Inspection sends no additional requests. It writes
to stderr and can be combined with `--limit`, `--offset`, and `--export-json`.

Duration is wall-clock time measured with a monotonic timer around the Requests
call. It includes connection setup when needed, response headers, downloading,
and decompression. It excludes JSON parsing, cache writes, and display.
Decoded body size counts the bytes after HTTP content decoding (for example,
gzip decompression), before JSON parsing. It is not the network transfer size
or the `Content-Length` header.

The status phrase comes from the standard HTTP status table. Media types appear
without parameters; missing or invalid values are marked unavailable. Request
URLs, raw headers, and body contents are excluded. HTTP error responses that
complete still show metadata before the error. A TLS failure, connection failure,
or timeout can prevent a complete response from being available.

Captured excerpt from a cold inspection and a cached repeat:

```text
[1/3] Loading species list...
[INSPECT] HTTP | GET | 200 OK | application/json | 229.1 ms | 185 B decoded
[ OK ] Selected bulbasaur (HTTP)
```

```text
[1/3] Loading species list...
[INSPECT] cache | no HTTP request sent
[ OK ] Selected bulbasaur (cache)
```

Cache hits never report an HTTP status, duration, or decoded HTTP body size.

## Offline OpenAPI inspection

Save an OpenAPI document as a local JSON file, then run:

```bash
python apiweave.py --openapi petstore.json
```

`--openapi FILE` accepts OpenAPI 3.x JSON documents up to 10 MiB. It cannot be
combined with the PokéAPI options `--limit`, `--offset`, `--export-json`, or
`--inspect`.

The overview covers declared servers, operations under `paths`, parameters,
request bodies, responses, security requirements, and a component index. The
index shows up to eight names per component group. Shared parameters appear
once per path; matching inline operation parameters are marked as overrides.
Large detail groups and overviews over 256 KiB (before terminal encoding)
are truncated. Details beyond the limits may be skipped, but the count still
covers all inline operations under `paths`. Characters the terminal cannot
encode are escaped.

OpenAPI 3.0 documents must include a `paths` object. References appear as labels:
APIWeave does not expand local or external references, validate full schemas,
or count callbacks and webhooks as operations. YAML is outside this scope.
The reader never contacts a server or generates requests. Its output describes
what the file declares and does not verify live behavior.

Captured excerpt from the published
[Swagger Petstore JSON](https://petstore3.swagger.io/api/v3/openapi.json),
saved locally as `petstore.json`. The banner and other operation rows are
omitted here.

```text
OFFLINE OPENAPI INSPECTION
Swagger Petstore - OpenAPI 3.0 | API version 1.0.27 | OpenAPI 3.0.4
Operations: 19
Declared server: /api/v3

GET /pet/findByStatus  Finds Pets by status.
  Parameter: status (query, string, required)
  Operation security: petstore_auth [write:pets, read:pets]
  Responses: 200 application/json, application/xml; 400; default

Components:
  schemas: Order, Category, User, Tag, Pet, ApiResponse
  requestBodies: Pet, UserArray
  securitySchemes: petstore_auth (oauth2), api_key (apiKey, header api_key)

Documented behavior only. No requests sent.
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
- **TLS configuration error:** Check the CA bundle path configured through
  `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE`. Certificate verification stays enabled.
- **Timeout, TLS connection error, connection error, or HTTP error:** Check the
  failed stage and verify your connection. Use `--inspect` for metadata on
  completed responses.
- **Incomplete or undecodable response body:** The response failed while it
  was being read or decoded, before JSON parsing.
- **Cache warning:** Check that your cache directory is writable. APIWeave still
  displays the result if it can fetch the data.
