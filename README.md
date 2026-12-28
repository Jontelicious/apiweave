# APIWeave

![APIWeave illustrated retro workstation with an HTTP request, JSON response and lavender accents](docs/social-preview.jpg)

**API & Web Data Inspection Toolkit**

**Request. Inspect. Analyze.**

APIWeave is a general-purpose terminal toolkit for making authorized HTTP and
HTTPS requests, inspecting responses, and analyzing local JSON, OpenAPI, HTML,
and website metadata offline. Save requests as profiles, then reuse them in
sequential workflows or bounded pagination.

**Current stable release:** [v1.18.0 — Bounded Offset Pagination](https://github.com/Jontelicious/apiweave/releases/tag/v1.18.0)

[Quick Start](#quick-start) · [Features](#features) · [Command reference](#usage) · [Workflows](#sequential-workflows) · [Releases](https://github.com/Jontelicious/apiweave/releases)

The cover is illustrative artwork; the [terminal banner](#multi-step-api-demonstration)
shows the application.

## Quick Start

Requires Git, Python 3.11.5 or later, pip and virtual-environment support.
Cloning from GitHub and fetching dependencies require internet access. On Linux:

```bash
git clone https://github.com/Jontelicious/apiweave.git
cd apiweave
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
apiweave --version
```

The version command prints `APIWeave 1.18.0` for the stable release. Run the
examples below from the checkout with the virtual environment active.

### 1. Inspect a JSON file (offline)

```bash
apiweave --read-json examples/document.json --json-path /data/0 --depth 1
```

The report selects the first catalogue record and shows `Root: object (5 fields)`.
It lists paths and types, such as `"/data/0/title": string`, without printing
scalar values.

### 2. Make a direct request (loopback HTTP)

From the checkout, start the bundled synthetic API in a separate terminal:

```bash
python3 examples/pagination_fixture.py
```

In the terminal with APIWeave installed, send one GET to the fixture:

```bash
apiweave --url http://127.0.0.1:8765/items
```

Expect HTTP `200 OK` and a JSON structure with `items` and `next_cursor`.
Keep the fixture running for the profile example below.

### 3. Select an OpenAPI operation and prepare a profile (offline)

```bash
apiweave --openapi examples/openapi-catalogue.json \
  --openapi-method GET --openapi-path '/products/{id}'
```

The report matches one of two operations and shows a required integer `id`
and an optional `language` query parameter. Before generating a profile, choose
a publication destination.

Publication requires an identifiable local Linux ext4, Btrfs, XFS or tmpfs
mount. The default temporary directory may use an unsupported filesystem.
Choose an existing parent you can read, write and search, owned by you or root.
If group- or world-writable, it must have the sticky bit. Check its filesystem
type and continue only if it meets the
[publication requirements](#new-file-publication-requirements):

```bash
publication_parent=/dev/shm  # Example only; replace with a suitable absolute path.
findmnt -no FSTYPE --target "$publication_parent"
```

Create a private temporary directory under the checked parent. This block
removes the generated profile and temporary directory on exit.

```bash
(
  set -eu
  profile_dir=$(mktemp -d -- "$publication_parent/apiweave-profile.XXXXXXXX")
  trap 'rm -f -- "$profile_dir/request-product.json"; rmdir -- "$profile_dir"' EXIT
  apiweave --openapi examples/openapi-catalogue.json \
    --openapi-method GET --openapi-path '/products/{id}' \
    --base-url https://api.example.com/v1 --path-param id=42 \
    --param language=en --generate-profile "$profile_dir/request-product.json"
  cat "$profile_dir/request-product.json"
)
```

Review the method (`GET`), destination (`https://api.example.com/v1/products/42`),
and query pair (`language=en`). Generation writes a new local file and sends no
requests. Do not execute this illustrative profile as written. The bundled
loopback fixture does not serve `/products/{id}`.

### 4. Review and run a reusable profile (loopback HTTP)

Use the bundled profile for the running fixture:

```bash
cat examples/request-items.json
apiweave --profile examples/request-items.json --json-path /items --max-items 1
```

The profile targets `GET http://127.0.0.1:8765/items`. This sends one request and
shows the structure of the `items` array, with one of its two entries displayed.
`--profile` executes the request; review the file first. The
[cursor pagination example](#local-demonstration) reuses this same profile.
Stop the fixture with Ctrl+C when finished.

Next: see the [everyday command reference](#everyday-command-reference) or the
[API-to-pagination walkthrough](#optional-uk-parliament-example). The original
[PokéAPI coursework demonstration](#multi-step-api-demonstration) is available separately.

## Contents

- [Features](#features)
- [Setup on Linux](#setup-on-linux)
- [Usage and command reference](#usage)
- [General-purpose HTTP requests](#general-purpose-http-requests)
- [Request profiles](#request-profiles)
- [Sequential workflows](#sequential-workflows)
- [Pagination](#pagination)
- [Manual demo requests and snapshots](#manual-demo-requests)
- [Offline JSON inspection and navigation](#offline-json-inspection-and-navigation)
- [Offline JSON comparison](#offline-json-comparison)
- [Offline OpenAPI inspection](#offline-openapi-inspection)
- [Generate a request profile from OpenAPI](#generate-a-request-profile-from-openapi)
- [Offline HTML inspection](#offline-html-inspection)
- [Offline website metadata inspection](#offline-website-metadata-inspection)
- [PokéAPI coursework demonstration](#multi-step-api-demonstration)
- [Multi-step request dependencies](#how-the-requests-depend-on-each-other)
- [Architecture and testing](#architecture)
- [Assignment and status](#assignment-and-status)
- [Changelog](#changelog)
- [Python compatibility](#python-compatibility)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Features

- General-purpose HTTP and HTTPS requests with `--url`: custom headers,
  environment-sourced credentials over HTTPS, JSON bodies, and bounded response
  inspection.
- Reusable JSON request profiles with `--profile`: execute exactly one
  validated `apiweave-request-v1` request definition through the same
  general-purpose request path, its protections, and its output controls.
- Bounded sequential workflows with `--workflow`: run one to eight validated
  `apiweave-request-v1` profiles in declared order against one shared origin,
  with optional V2 bindings from earlier JSON responses, structural display
  limits, fail-fast execution, and a final step summary.
- Bounded pagination with `--paginate`: inspect up to eight JSON pages from a
  fixed GET profile using a documented cursor or offset-and-limit convention.
- Response output control with `--url` and `--profile`: `--headers-only` for
  header-only display, and `--json-path`, `--depth` and `--max-items` for JSON
  display control, shared with offline JSON inspection.
- PokéAPI demonstration with single-page pagination, dependent requests,
  response caching, metadata inspection, and optional single-species JSON export.
- Fixed public demo requests (JSONPlaceholder, Postman Echo) with automatic
  HTTP response metadata and optional snapshot saving.
- Offline inspection of local OpenAPI 3.x documents with method and path
  filtering.
- Offline [request profile generation](#generate-a-request-profile-from-openapi)
  from an explicitly selected `GET` or `HEAD` in OpenAPI 3.0/3.1 JSON.
  Supply a base URL and supported path and query values, then execute separately.
- Offline inspection and comparison of `apiweave-response-v1` response
  snapshots, including snapshots from earlier APIWeave versions.
- Offline JSON structure inspection with JSON Pointer navigation and bounded
  display depth, also available for saved responses and live `--url` JSON
  responses, plus offline comparison of two local JSON documents with optional
  subtree selection.
- Offline HTML inspection and structured extraction with JSON and CSV export.
- Offline website metadata inspection for `robots.txt`, `security.txt`,
  `llms.txt`, XML sitemaps and sitemap indexes, and HTTP response header captures.
- Four direct runtime dependencies: `requests`, `beautifulsoup4`, `urllib3`,
  and `soupsieve`.

## Setup on Linux

For this checkout, you need Git and Python 3.11.5 or later with `venv` and pip. Installing dependencies,
fetching uncached PokéAPI data, and sending demo requests require internet access.
If repository access is restricted, authenticate with GitHub before cloning.

```bash
git clone https://github.com/Jontelicious/apiweave.git
cd apiweave
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

In a new shell, run `source .venv/bin/activate` again from the repository directory.

### Install the terminal command

The setup above remains the coursework-compatible way to run `python apiweave.py`.
To install the command, create and activate a virtual environment as above.
From the verified checkout, run this instead of installing `requirements.txt`:

```bash
python -m pip install .
apiweave --version
apiweave --help
```

For development, use `python -m pip install -e .` instead. Source changes are
then available through the installed command; reinstall after changing package
metadata, dependencies, or entry points.

Alternatively, build a wheel from the checkout and install that local artifact
in a separate virtual environment:

```bash
python -m pip wheel --no-deps --wheel-dir dist .
python -m pip install ./dist/apiweave-1.18.0-py3-none-any.whl
```

With pipx already installed and its executable directory on PATH, use
`pipx install .` from the checkout or
`pipx install ./dist/apiweave-1.18.0-py3-none-any.whl` for the local wheel.
This creates an isolated environment without installing into system Python or
requiring virtual environment activation. Check the selected interpreter
if sitemap inspection is needed: pipx does not change the linked Expat version.

The installed command can be run from any working directory. Relative input and
output paths are interpreted relative to that directory, not the checkout.
The checkout and source distribution contain the example files. Installing
either distribution gives you the command and application modules, without
the examples. Run the examples from the checkout or unpacked source
distribution, or copy the required files to your working directory.

### Upgrade or remove

After updating and verifying the checkout, run
`python -m pip install --upgrade .` in the installation environment, or repeat
`python -m pip install -e .` for an editable installation. For a wheel install,
pass the path to the new verified wheel to `python -m pip install --upgrade`.

For a pipx-managed installation, reinstall from the updated local checkout or
new local wheel using `pipx install --force .` or
`pipx install --force /path/to/new-wheel.whl`. Check `pipx list` first to
confirm that APIWeave is the intended existing installation. Do not fetch
APIWeave by name from a public package index; it is not published there.

Remove an installed package with `python -m pip uninstall apiweave` in its
virtual environment, or `pipx uninstall apiweave` for pipx. Uninstalling does not
remove your exports or the PokéAPI cache at `$XDG_CACHE_HOME/apiweave` when
XDG_CACHE_HOME is absolute, or `~/.cache/apiweave` otherwise.

## Usage

Run these examples from the checkout. With dependencies installed, you can
replace `apiweave` with `python apiweave.py`. Run `apiweave --help` for grouped
options and defaults, or `apiweave --version` for the installed version.
Both are offline. Use `--version` on its own.

### Everyday command reference

**Offline — read local files; generation writes a new local file.**

| Task | Example |
| --- | --- |
| [Inspect JSON with a pointer](#offline-json-inspection-and-navigation) | `apiweave --read-json examples/document.json --json-path /data/0 --depth 1` |
| [Compare two JSON subtrees](#offline-json-comparison) | `apiweave --compare-json examples/document.json examples/document-after.json --json-path /data` |
| [Read a snapshot](#offline-snapshot-analysis) | `apiweave --read-response examples/response-before.json --json-path /items/0` |
| [Compare snapshots](#offline-snapshot-analysis) | `apiweave --compare-responses examples/response-before.json examples/response-after.json` |
| [Select a documented operation](#offline-openapi-inspection) | `apiweave --openapi examples/openapi-catalogue.json --openapi-method GET --openapi-path '/products/{id}'` |
| [Generate a profile from OpenAPI](#generate-a-request-profile-from-openapi) | See [Quick Start step 3](#3-select-an-openapi-operation-and-prepare-a-profile-offline) for `--generate-profile`. |
| [Extract HTML tables](#structured-html-extraction) | `apiweave --html examples/page.html --tables` |
| [Inspect website metadata](#offline-website-metadata-inspection) | `apiweave --metadata robots examples/robots.txt` |

**HTTP — sends requests.** Start the [loopback fixture](#local-demonstration)
for local examples. The two public workflow examples contact their named APIs.
Review the workflow and all referenced profiles before running them.

| Task | Example | Destination |
| --- | --- | --- |
| [Send a direct GET with query parameters](#general-purpose-http-requests) | `apiweave --url http://127.0.0.1:8765/offset-items --param skip=0 --param take=2` | Loopback |
| [Show final headers and body values](#general-purpose-http-requests) | `apiweave --url http://127.0.0.1:8765/items --show-headers --show-body` | Loopback |
| [Show headers without body output](#general-purpose-http-requests) | `apiweave --url http://127.0.0.1:8765/items --headers-only` | Loopback |
| [Show the value at a JSON Pointer](#general-purpose-http-requests) | `apiweave --url http://127.0.0.1:8765/items --json-path /items/0 --show-body` | Loopback |
| [Run one reusable request](#request-profiles) | `apiweave --profile examples/request-items.json` | Loopback |
| [Run fixed steps in order](#sequential-workflows) | `apiweave --workflow examples/workflow-pokemon.json` | Public PokéAPI |
| [Bind an earlier JSON value to a later query](#dependent-requests-v2) | `apiweave --workflow examples/workflow-user-posts.json --max-items 3` | Public JSONPlaceholder |
| [Continue with a cursor](#cursor-pagination) | `apiweave --paginate examples/pagination-items.json --depth 1 --max-items 1` | Loopback |
| [Advance by offset and limit](#offset-pagination) | `apiweave --paginate examples/pagination-offset-items.json --depth 1 --max-items 1` | Loopback |
| [Save a JSON response snapshot](#general-purpose-response-snapshots) | `apiweave --profile examples/request-items.json --save-response items-before.json` | Loopback |

See also [fixed demo requests](#manual-demo-requests). Running APIWeave with
no arguments starts the original [PokéAPI demo](#multi-step-api-demonstration),
which can send HTTP requests on cache misses.

### Choose the right output controls

- **Structural inspection** shows JSON paths, types, and container sizes.
  Add `--json-path` with an [RFC 6901 JSON Pointer](#json-pointer-rules) to
  `--url`, `--profile`, `--read-json`, or `--read-response` to select a subtree.
  Combine it with `--depth` and `--max-items` to limit display, independent
  of validation and ingestion. `--compare-json` also accepts a pointer, but
  neither comparison mode accepts display limits.
- **Values and headers** are opt-in for general-purpose requests. With `--url`
  or `--profile`, use `--show-body` for the body or a JSON value selected by
  `--json-path`. Add `--show-headers` if you want both. `--show-body` cannot
  use `--depth` or `--max-items`. Use `--headers-only` by itself among output
  controls; it still reads the response within normal limits. Offline JSON
  and snapshot inspection have no `--show-body` option.
- **Reusable definitions** keep request fields in their profiles. Do not mix
  `--url` or request overrides with `--profile`. Workflows and pagination
  accept `--depth` and `--max-items`, but no pointer selection for display,
  header or body output, or snapshot saving. Choose one mode per command.

### Authorization and data handling

- Send HTTP only to authorized destinations. Workflows stay on one origin;
  pagination keeps a fixed endpoint. Response-derived values can populate
  configured query parameters, not choose a destination. Request and response
  limits still apply. A pagination run can stop at its page limit before the
  collection ends; a mutable collection may yield inconsistent observations.
- For `--url` and `--profile`, explicit `--header-env NAME=ENV_VAR` reads the
  named environment variable for HTTPS. Keep secrets out of profile files
  and ordinary CLI arguments. Body output and unrecognized header values can
  expose sensitive data. Field names and metadata can also be sensitive.
- `--save-response` deliberately persists response values. With `--url` or
  `--profile`, [saving a snapshot](#general-purpose-response-snapshots) requires
  an eligible GET without custom headers, including credential headers. It
  rejects pointer selection and headers-only output. A snapshot is processed JSON,
  not a raw HTTP capture. Use a new filename on a
  [supported filesystem](#new-file-publication-requirements); publication can
  still fail after HTTP has been sent.

APIWeave reports observations; it does not automatically identify vulnerabilities.
The banner and progress go to stderr, while reports go to stdout. The terminal
palette is Balanced Catppuccin Mocha. Use `NO_COLOR=1` to disable colour;
redirected streams are plain text. Exit status is `0` for success or help,
`1` for runtime errors, and `2` for invalid arguments.

## Offline examples

The `examples/` directory contains small synthetic files so every offline mode
can be tried without downloading a document or capturing a snapshot. Run the
commands from the repository root:

```bash
python apiweave.py --read-json examples/document.json
python apiweave.py --read-json examples/document.json --json-path /data/0 --depth 1
python apiweave.py --openapi examples/openapi.json
python apiweave.py --openapi examples/openapi.json --openapi-method GET
python apiweave.py --openapi examples/openapi.json --openapi-path /species
python apiweave.py --openapi examples/openapi.json --openapi-method GET --openapi-path '/species/{name}'
python apiweave.py --openapi examples/openapi.json --openapi-path /legacy
python apiweave.py --read-response examples/response-before.json
python apiweave.py --compare-responses examples/response-before.json examples/response-after.json
python apiweave.py --compare-json examples/document.json examples/document-after.json
python apiweave.py --compare-json examples/document.json examples/document-after.json --json-path /data
python apiweave.py --html examples/page.html
```

`examples/openapi.json` demonstrates shared path-level parameters, inline
operation parameters, and filtering. It also contains `/legacy`, a path item
with only path-level metadata and no operations: path-only filtering skips it
and reports `No matching operations.` `examples/response-before.json` and
`examples/response-after.json` are valid `apiweave-response-v1` snapshots whose
comparison reports separate metadata and response changes. `examples/page.html`
is a fictional library page with a GET search form, POST login form, and catalogue
table. All example data is fictional; the files contain no credentials, private
service information, or captured personal data.

`examples/document.json` is a fictional library catalogue with nested records,
arrays, scalar types, empty containers and keys that demonstrate pointer escaping.
`examples/request-pikachu.json` is a non-sensitive `apiweave-request-v1`
request profile for `--profile`; executing it contacts the public PokéAPI
Pokémon resource.

## Multi-step API demonstration

![APIWeave terminal banner](docs/banner.png)

This original Laboration 1 proof of concept is retained for instructors and
other evaluators. It uses the public [PokéAPI](https://pokeapi.co/v2), not the
school's original flag challenge. It demonstrates single-page pagination,
dependent requests, response validation, and caching.

With the default limit of one, the demonstration has three stages:

1. Retrieve the species list using `limit` and `offset` query parameters.
2. Extract the selected species URL and retrieve its details.
3. Extract the evolution-chain URL and retrieve the evolution family.

Each subsequent operation uses data returned by the preceding response.
To observe three fresh live requests rather than previously cached results,
use a new temporary cache directory:

```bash
XDG_CACHE_HOME="$(mktemp -d)" apiweave --inspect
```

With the virtual environment active, `python apiweave.py --inspect` is an
equivalent way to run the demonstration from the checkout. The `--inspect`
option reports HTTP metadata for each live stage and explicitly labels cached
results. See [How the requests depend on each other](#how-the-requests-depend-on-each-other)
for the data flow, validation and cache behaviour.

```bash
apiweave --limit 2 --offset 3 --inspect
apiweave --export-json result.json
```

`--limit N` processes up to `N` species from one page (1–20, default `1`).
`--offset N` starts at a zero-based position (default `0`). The first command
processes the fourth and fifth species in order. With no arguments, APIWeave
processes only the first species.

`--export-json FILE` requires `--limit 1`; higher limits exit `2` before
network activity. The terminal result still appears. The export contains
`species` and an `evolution` tree with `name` and `evolves_to` fields. It excludes
raw API responses and terminal messages. Choose a new filename with no trailing
slash and follow the [new-file publication requirements](#new-file-publication-requirements).
The export never overwrites an existing file. It requests mode `0666`, limited
by the umask or inherited POSIX ACL. A cleanup failure after a successful save
produces a warning and still exits successfully. Without `--export-json`,
APIWeave saves no report.

### PokéAPI example output

Example `python apiweave.py` run with an empty local cache:

```text
    .----------------------------------------------------.
  o | APIWeave v1.18.0                                   | o
  o | API & Web Data Inspection Toolkit                  | o
  o |----------------------------------------------------| o
  o | ADDR   HEX                         ASCII           | o
  o | 0000   41 50 49 57 65 61 76 65     APIWeave        | o
  o | 0008   47 45 54 3e 4a 53 4f 4e     GET>JSON        | o
  o | 0010   55 52 4c 3e 4e 45 58 54     URL>NEXT        | o
    '---v----v----v----v----v----v----v----v----v----v---'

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
to stderr and can be combined with `--limit`, `--offset`, or single-species export.

Duration is wall-clock time measured with a monotonic timer around the Requests
request. It includes connection setup when needed, response headers, and body
reads. It excludes JSON parsing, cache writes, and display. The displayed body
size counts the identity-encoded response bytes read before JSON parsing.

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
PokéAPI requests use identity encoding and reject bodies above 2 MiB before
parsing. Oversized cache entries are ignored so normal fetching can resume.

## General-purpose HTTP requests

Use `--url` with an endpoint you are authorized to contact. These examples assume
you already have a service listening on the given loopback port:

```bash
apiweave --url 'http://127.0.0.1:8080/items?active=true' \
  --param 'tag=books' --param 'tag=maps' --header 'Accept: application/json'
apiweave --url 'http://127.0.0.1:8080/items' --method POST \
  --json '{"name":"example"}' --show-body
apiweave --url 'http://127.0.0.1:8080/items' --show-headers
apiweave --url 'http://127.0.0.1:8080/items' --show-headers --show-body
apiweave --url 'http://127.0.0.1:8080/items/1' --method PATCH \
  --json-file patch.json --header 'Content-Type: application/json-patch+json'
apiweave --url 'https://localhost:8443/items' --method HEAD \
  --header-env Authorization=APIWEAVE_AUTH --ca-bundle lab-ca.pem --timeout 5
```

For example, inspect the Bulbasaur record from PokéAPI using the 1 MiB default,
or set a 4 MiB limit explicitly:

```bash
apiweave --url 'https://pokeapi.co/api/v2/pokemon/bulbasaur'
apiweave --url 'https://pokeapi.co/api/v2/pokemon/bulbasaur' --max-response-size 4
```

Response output controls in live HTTP usage. `--headers-only` applies to
`--url` and `--profile`; `--json-path`, `--depth` and `--max-items` are the
shared JSON controls, also available for offline JSON inspection
(`--read-json`) and saved responses (`--read-response`):

```bash
apiweave --url https://pokeapi.co/api/v2/pokemon/pikachu --headers-only
apiweave --url https://pokeapi.co/api/v2/pokemon/pikachu --json-path /moves --depth 1
apiweave --url https://pokeapi.co/api/v2/pokemon/pikachu --json-path /moves --max-items 5
```

- `--headers-only` prints the response metadata line and the final-response
  header block, and suppresses body and JSON display. It does not require
  `--show-headers`, and it cannot be combined with `--show-body`,
  `--show-headers`, `--json-path`, `--depth`, or `--max-items`; invalid
  combinations exit `2` before any network activity. JSON responses still
  pass the established ingestion and JSON validation, so malformed or
  over-deep JSON fails with the ordinary diagnostics and exit status while
  body output stays suppressed.
- `--json-path POINTER` applies the same RFC 6901 selection as offline JSON
  inspection to a live JSON response, after the response passed ingestion and
  parsing safeguards. The selected subtree renders through the shared
  structural renderer, including its `Selected path:` line. Navigating a
  non-JSON or empty response, or a pointer that does not resolve, exits `1`
  with a clear diagnostic. With `--show-body`, the selected value itself is
  printed as escaped JSON; if JSON validation fails, no raw body is printed,
  so unselected response content stays hidden.
- `--depth N` and `--max-items N` keep their offline meanings for live JSON
  responses; both affect presentation only. Neither rejects a non-JSON
  response, and neither can be combined with `--show-body`, which renders
  the body without structural limits.

- Omit `--method` for `GET`. Other methods: `HEAD`, `OPTIONS`, `POST`, `PUT`,
  `PATCH`, and `DELETE`. Only `POST`, `PUT`, and `PATCH` accept a body.
- Use an explicit `http://` or `https://` URL. Localhost, private addresses,
  ASCII DNS names, IPv4, bracketed IPv6, and custom ports work. Percent-encode
  URL punctuation or non-ASCII text where required. URL credentials, fragments,
  control characters, and IPv6 zone identifiers are rejected.
- `--param KEY=VALUE` appends an encoded pair, preserving existing parameters
  and repeated names. The request target is capped at 8 KiB. Up to 32 additions
  are allowed. Literal and environment-sourced headers share a cap of 32 fields
  and 16 KiB. Header names must be distinct, ignoring case. The client controls
  `Host`, framing, connection headers, and `Accept-Encoding: identity`.
- Supply `--json VALUE` or `--json-file FILE`, not both. The client validates
  strict UTF-8 JSON up to 64 KiB, rejecting duplicate keys, non-finite numbers,
  and excessive nesting. It sends the original bytes. `Content-Type` defaults to
  `application/json`; use `--header` to set another valid media type.

Set `APIWEAVE_AUTH` in the environment with the full header value, including any
scheme such as `Bearer`. `--header-env` reads only the named variable and requires
HTTPS. Recognized credential header names require `--header-env`; recognition is
not comprehensive. Keep secrets out of ordinary CLI arguments, including URLs,
query parameters, headers, and inline JSON. Arguments may be visible in shell
history or process listings. No credentials or proxy settings are loaded
automatically. HTTPS always verifies the certificate and hostname. An explicit
`--ca-bundle` takes precedence over `REQUESTS_CA_BUNDLE`, then `CURL_CA_BUNDLE`,
then the default CA bundle.

Stderr shows status, standard reason phrase, elapsed time, media type, and
decoded body size. Timing runs through receipt or early termination of the
body. Body size is unavailable after an incomplete read. Empty responses and
`HEAD` responses have zero body bytes. The socket-operation timeout defaults
to 10 seconds and accepts `0.1`–`60` seconds. It applies to connection attempts
and socket I/O, including read inactivity. It does not bound DNS resolution or
set a total elapsed-time deadline.

The client accepts up to eight informational responses, including `100 Continue`
and `103 Early Hints`, before the final response on the same connection. It
rejects protocol upgrades and requires a terminating blank line for each header
section. Chunked responses require CRLF after each chunk's data and at the end of
the trailer section. The client accepts spaces and horizontal tabs around
`Transfer-Encoding: chunked` but rejects conflicting framing.

`--url` accepts up to 1 MiB (1,048,576 bytes) of response body by default. Use
`--max-response-size N` once to select an integer limit from 1 through 16 MiB.
This option works with `--url`, `--profile`, `--workflow`, and `--paginate`.
Invalid use exits `2` before networking.
A body over the selected limit exits `1` with `Response body exceeds the N MiB
limit.` and no body output. A valid oversized `Content-Length` is rejected
before the body read. Chunk framing metadata has a separate 64 KiB limit.
The client also rejects compressed and incomplete bodies.

Decoding and rendering apply their own limits, independent of the configured
response size. Before parsing, JSON must fit a structural budget of 1,000,000
units. A single-pass scanner counts each object or array start, comma, colon,
key string and scalar value as one unit. A complete number counts once,
including its sign, fraction and exponent. Escaped quotes and structural
characters inside strings do not add units. The budget bounds the parsed object
graph for wide or repetitive structures while accepting every valid 512 KiB
offline document. A response over the budget exits `1` with `Response JSON
exceeds the structural complexity budget.` Rendering keeps fixed limits:
structural reports cap at 256 KiB with a truncation notice, formatted JSON at
512 KiB, and raw `--show-body` display at 64 KiB. Formatted JSON checks exact
escaped size before rendering. Field paths check both JSON Pointer and JSON
string escaping before expanding each segment.

Stdout shows a bounded structure report for JSON media types. It includes field
names and types, but no scalar values. Arrays render compactly: when rendering
reaches an array, at most 10 of its entries are shown by default, followed by a
line such as `... (item limit; 15 items not shown)` that counts exactly how
many entries were omitted from display, provided the remaining report budget
still fits that line; otherwise the report's own truncation notice applies.
The array's own line still reports its full length, so display truncation is
distinguishable from the actual response data. Object keys are not capped by
the item limit, though the depth limit and the report budget can still leave
individual keys or entries unshown. Use `--max-items N` to change the
per-array limit; the default is 10 and the maximum is 1000. JSON Pointer
navigation resolves against the complete parsed response and is independent
of structural display truncation. These display limits are presentation only:
they never change response ingestion, the `--max-response-size` limit, or
JSON parsing budgets.
`--show-body` explicitly displays escaped JSON, UTF-8 text, or a byte
representation. This output can expose sensitive response data. The JSON
validation depth limit (512 levels), structural report limit (256 KiB),
formatted JSON limit (512 KiB), and 64 KiB raw display limit are enforced
independently of `--max-response-size`. `--show-body` exits `1` if formatted
JSON exceeds its limit or if a text or binary body exceeds the 64 KiB raw
display limit. The escaped preview of invalid JSON is also limited to bodies
of at most 64 KiB.

Add `--show-headers` (once, with `--url` or `--profile`) to display the headers
of the final response before any body output. Because redirects are not
followed, the
displayed headers are always the final response received; informational 1xx
header sections are never shown. Repeated header fields appear as separate
lines, and fields print in sorted name order for readability. Header order
carries no security meaning. `--headers-only` prints the same header block
through the same formatting and redaction path, and additionally suppresses
body and JSON display. It is a presentation option only: the request keeps
its method, framing, TLS, redirect, credential and timeout protections, the
response body is still read within the established size limits, and JSON
responses still pass the established JSON validation.

Every header name and value is treated as untrusted server input. Control
characters, ANSI escape sequences, and line breaks render as visible escapes,
so each header stays on one output line. Each value is capped at 160 displayed
characters before these escapes and any output-stream encoding adjustments,
excluding the appended `...` truncation suffix. Because one escaped character
can occupy several characters, escaping can increase the final displayed
length. On terminals whose encoding cannot represent a printable character,
it appears as a backslash escape instead of failing the request.

Recognized sensitive values are fully replaced with `[REDACTED]`. This covers
credential-like names under the same policy that protects request headers
(including `Set-Cookie`, `X-Access-Token`, `X-Auth-Token`, and `X-CSRF-Token`),
the challenge headers `WWW-Authenticate` and `Proxy-Authenticate`, and the
URI-valued headers `Location`, `Content-Location`, and `Link`. Their field
names still appear in the header block; only their values are replaced.
URI-valued headers are redacted whole; their destinations are never followed,
resolved, or fetched. Redaction is not exhaustive: unrecognized sensitive
headers can still appear, so treat `--show-headers` output like `--show-body`
output and keep it away from terminals, logs, and screenshots that untrusted
people can read. A response whose body fails ingestion or the established
validation and size checks is rejected with no header block, consistent with
the existing no-body-output contract. A body that is ingested successfully
but then fails JSON validation may already have shown its header block.

Response headers are informational metadata about a response. They describe
what a server returned on one occasion; they are not conclusive evidence about
security. A missing header does not prove a vulnerability, and a present
header does not prove a protection. Decide security questions from the
service's own documentation and verified configuration, not from one observed
response.

General-purpose responses are never cached. They are saved as snapshots only
when `--save-response` is given explicitly; see
[General-purpose response snapshots](#general-purpose-response-snapshots).
The 512 KiB snapshot cap still applies to `--save-response`, with fixed demo
requests and with `--url`. Redirects are reported without following them, and their
`Location` header values are always redacted, including under `--show-headers`
and `--headers-only`; the field name may still appear in the header block.
The client sends no retries and never follows links
from response bodies.

Exit codes: `0` for a successfully processed 2xx response, `1` for non-2xx
responses or runtime failures, and `2` for invalid request arguments. HTTP
errors still show status and any bounded response inspection available.

## Request profiles

A request profile is a local JSON file that defines exactly one HTTP request.
`--profile FILE` validates the file and executes that one request through the
same general-purpose request path as `--url`, with the same protections,
reporting, and output controls. The repository contains a non-sensitive
example that targets the documented PokéAPI Pokémon resource:

```bash
python apiweave.py --profile examples/request-pikachu.json
```

Running a profile initiates network activity toward the destination written in
the file. Treat a profile file as an executable request definition: read and
trust it before executing it, the same way you would read a shell script.
Only use authorized destinations. Do not put secrets in profiles: profile
contents are transmitted to the destination. The credential-name filter on
profile headers recognizes known names only and is not comprehensive secret
detection.

### Profile schema

A profile is strict UTF-8 JSON with exactly two top-level fields, `schema` and
`request`:

```json
{
  "schema": "apiweave-request-v1",
  "request": {
    "method": "GET",
    "url": "https://pokeapi.co/api/v2/pokemon/pikachu",
    "params": [],
    "headers": {
      "Accept": "application/json"
    }
  }
}
```

Supported `request` fields:

- `url` (required string): an HTTP or HTTPS URL under the same rules as
  `--url`, including the 8 KiB request-target limit and the rejection of
  credentials, fragments and invalid escapes.
- `method` (optional string, default `GET`): one of the supported methods
  `GET`, `HEAD`, `OPTIONS`, `POST`, `PUT`, `PATCH`, `DELETE`.
- `params` (optional array): each entry is a two-element array of the
  parameter name and value. Ordering and repeated names are preserved, and
  the pairs pass through the same encoding path as `--param`. A parameter
  name cannot contain `=`, because that sign is the `KEY=VALUE` separator.
- `headers` (optional object): maps header names to nonsecret string values.
  Profile headers go through the same validation as `--header`: reserved
  transport headers and credential-like names are rejected, names must be
  distinct ignoring case, and the combined 32-field / 16 KiB caps include any
  `--header-env` values.
- `json` (optional): any native JSON value, including an explicit `null`.
  Only `POST`, `PUT`, and `PATCH` accept it. A missing `json` field sends no
  body; `"json": null` sends the JSON document `null`. The value's original
  JSON source bytes are transmitted: internal whitespace and numeric
  representation, including exponent forms and full decimal precision, are
  preserved exactly. Those bytes count toward the established 64 KiB
  request-body limit and pass the same strict JSON validation as `--json`
  bodies.

Unknown fields, wrong types, unknown schema identifiers, and incompatible
method/body combinations are rejected. Duplicate JSON keys, non-finite
numbers, malformed UTF-8, and excessive nesting are rejected by the same
strict decoder the offline modes use. The complete profile file is limited to
128 KiB and must be a regular local file. Every configuration failure exits
`2` with a terminal-safe diagnostic before any network activity, and errors
never echo profile values or keys.

### Request definitions versus execution options

The profile defines the request: URL, method, parameters, headers, and body.
The command line defines how it executes: `--timeout`, `--max-response-size`,
`--ca-bundle`, `--header-env`, `--show-body`, `--show-headers`,
`--headers-only`, `--json-path`, `--depth`, `--max-items`, and
`--save-response` all work with `--profile` under their existing rules.
There is no merging or overriding: `--url`, `--method`, `--param`, `--header`,
`--json`, and `--json-file` are rejected alongside `--profile`, and a repeated
`--profile` exits `2`.

Credentials stay explicit at runtime: pass `--header-env NAME=ENV_VAR` to read
a header value from an environment variable (HTTPS only). Profiles cannot
substitute environment variables or read credentials at runtime, so do not
store secrets in profile contents. A
profile containing nonempty custom headers cannot save response snapshots;
the same restriction that applies to `--header` applies to profile headers,
and duplicate header names against `--header-env` values are rejected
ignoring case. Other snapshot rules are unchanged: `GET` only, one snapshot
destination, and the eligible-response requirements documented under
[General-purpose response snapshots](#general-purpose-response-snapshots).

Structural output works the same way as with `--url`:
`--json-path /moves --max-items 5` selects and bounds the display of a JSON
Pointer subtree, `--headers-only` shows metadata and final-response headers
only, and `--show-body` renders the escaped body.

## Sequential workflows

`--workflow FILE` runs a local JSON workflow document that describes a short,
ordered sequence of HTTP requests. Each step references an existing
`apiweave-request-v1` request profile by path, so a workflow reuses profile
validation, request construction, and every protection of the single-request
modes without introducing a second request format. The repository contains a
non-sensitive two-step PokéAPI example:

```bash
python apiweave.py --workflow examples/workflow-pokemon.json
```

Only executed steps send network requests, and execution stops at the first
failure. Treat a workflow file like an executable script: read and trust it,
and every profile it references, before executing it. Only use authorized
destinations.

### Workflow schema

A workflow is strict UTF-8 JSON with exactly two top-level fields, `schema`
and `steps`. Use `apiweave-workflow-v1` for fixed requests or
`apiweave-workflow-v2` to optionally bind values from earlier JSON responses.

```json
{
  "schema": "apiweave-workflow-v1",
  "steps": [
    {
      "id": "pikachu",
      "profile": "request-pikachu.json"
    },
    {
      "id": "bulbasaur",
      "profile": "request-bulbasaur.json"
    }
  ]
}
```

Each V1 step contains exactly two fields. V2 requires the same fields and
also accepts an optional `query_from` array:

- `id` (required string): a terminal-safe step identifier of 1–64 ASCII
  letters, digits, dots, hyphens, or underscores, starting with a letter or
  digit. Identifiers must be unique; they appear verbatim in reports, so no
  path separators, whitespace, or control characters are accepted.
- `profile` (required string): the path of an `apiweave-request-v1` profile
  file. A relative path resolves against the workflow file's own directory,
  never against the current working directory; an absolute path is used as
  given.

Unknown fields, wrong types, unknown schema identifiers, and malformed
documents are rejected. The workflow file is limited to 128 KiB, must be a
regular local file, and must contain between 1 and 8 steps.

### Dependent requests (V2)

[This example](examples/workflow-user-posts.json) requests users from
[JSONPlaceholder](https://jsonplaceholder.typicode.com/), then filters posts
by the first user's ID. Both requests use the same origin and need no credentials.
Running the example contacts that public API.

```bash
python apiweave.py --workflow examples/workflow-user-posts.json
```

```json
{
  "schema": "apiweave-workflow-v2",
  "steps": [
    {"id": "users", "profile": "request-users.json"},
    {
      "id": "posts",
      "profile": "request-posts.json",
      "query_from": [
        {"name": "userId", "step": "users", "pointer": "/0/id"}
      ]
    }
  ]
}
```

Each binding has exactly three fields:

- `name`: a nonempty destination query parameter name, without `=`, control
  characters, invalid Unicode, or a recognized credential-like name.
- `step`: the ID of an earlier `GET` step. A `HEAD` step can receive query
  parameters but cannot supply a value.
- `pointer`: a JSON Pointer into the complete validated source response.
  `""` selects the entire document if it is a supported scalar.

A step can have up to eight bindings with distinct names. Values must be
strings of at most 1024 UTF-8 bytes (including empty strings) or signed
64-bit integers, sent as decimal strings. Booleans, floats, null, arrays,
objects, invalid Unicode, and control or format characters are rejected.

Bindings append URL-encoded query parameters in declaration order. They do
not replace existing parameters, even when a name repeats in the profile.
The profile's explicit parameters and bindings together allow at most
32 entries. Any query already in the profile URL also counts toward the
8 KiB encoded request-target limit.

### Validation, execution order, and fail-fast behaviour

Before the first request is sent, the workflow document and every referenced
profile are read and validated. Profile URLs and static parameters pass the
established `--url` validation, profile headers pass the established
`--header` validation, and all steps must target the same
canonical origin (scheme, hostname, and effective port; equivalent IPv6
literal spellings compare as one address, and no DNS resolution is
performed). V2 also validates binding definitions, earlier-step references,
pointer syntax, and the static contribution to query limits. Invalid,
duplicated, or oversized step identifiers are reported
by step number only and never echoed as terminal text. Any configuration
failure exits `2` without network activity, including an invalid later step.

Validated steps run in declared order without rereading files. A step sends
at most one request. V2 extracts required values after the source response
is validated and rendered. Missing JSON, an unresolved pointer, or an
unsupported value fails the source step with a binding error and exit `1`.
The HTTP outcome and rendered output are preserved. Before sending a
dependent request, V2 checks the complete encoded request target. If it
exceeds 8 KiB, the destination step fails with exit `1` and sends no request.

The banner appears once. Before each request, `[STEP 1/2] users` identifies
the step and `[REQUEST]` shows only the method and origin. Each response
includes inspection metadata and a bounded structural report when JSON is
available. After all required values for a V2 source step resolve, `[BIND]`
reports the source ID, destination ID, and value count once per destination:
`[BIND] users -> posts | 1 value resolved`. These diagnostics omit request paths,
query strings, parameter names, pointers, bound values, headers, and credentials.

Execution stops at the first failure. After a successful banner write, the
final `WORKFLOW SUMMARY` reports completed, failed, and unexecuted steps
if the summary write to stdout succeeds. Only a fully successful workflow
exits `0`. The workflow determines step outcomes from the structured HTTP
result, applicable response validation, required value extraction and binding
validation, final destination request-target validation, and completion of
required presentation. It never parses terminal output. A source step can fail
binding validation after a successful HTTP response. A destination step can
fail request-target validation before it sends a request. A failed stdout
write is a presentation failure and ends the run with exit `1`.

If the banner write fails, the workflow exits `1` before any request and
prints no summary. If a `[STEP]` or `[REQUEST]` announcement fails, the
attempted step counts as failed and sends no request. If a diagnostic fails
after a request has run, the step keeps its outcome. Either failure exits
`1` and leaves later steps unexecuted.

### Supported options and methods

Workflow steps support `GET` and `HEAD` profiles only. `--workflow` accepts
`--timeout` (0.1–60 seconds) and `--max-response-size` (1–16 MiB) for every
step, plus two structural display options for both V1 and V2:

- `--depth N`: `0–10`, default `2`. Depth `0` shows the root without its children.
- `--max-items N`: `1–1000`, default `10` entries per displayed array.

These controls apply to every applicable JSON response and preserve the
existing report-size and truncation safeguards. V2 bindings still use the
complete validated JSON, including values omitted from the report. Request
execution and response validation remain unchanged.

```bash
apiweave --workflow examples/workflow-user-posts.json --max-items 3
apiweave --workflow examples/workflow-user-posts.json --depth 1 --max-items 3
```

Specify each option at most once. Invalid values, repeated options, and
conflicting modes exit `2` before network activity. The timeout applies per
socket operation. Workflows do not support custom CA bundles, JSON Pointer
display selection (`--json-path`), raw body or header display, snapshot
saving, or forwarding headers or credentials between steps.

A step succeeds when its HTTP status is 2xx, its bounded response ingestion
completes, and any applicable response validation succeeds. Valid HTML,
plain text, empty HTTP 200 responses, HTTP 204 responses, and an explicit
JSON null are all successful HTTP outcomes; a zero-byte response labelled
as JSON carries no JSON data, consistent with individual request behaviour.
A V2 source step also needs every required binding to resolve to a supported
value before the step completes. A step fails on a non-2xx status, a
transport, timeout, or TLS failure, a body over
the response-size limit, or a nonempty declared-JSON body that fails the
established strict decoding and structural budgets. Structural JSON output
appears when validated JSON is available; other successful responses report
only their request and inspection metadata. Fail-fast behaviour is
unchanged: the first failing step ends the run.

### Security boundaries and limitations

The protections of the single-request modes apply unchanged, including URL
and authority validation, reserved-header and credential-name rejection,
TLS verification, redirect rejection, HTTP framing and content-encoding
checks, response limits, JSON decoding budgets, and terminal-safe rendering.
V2 binds only query values. Scheme, hostname, port, path, method, headers,
credentials, and body cannot change based on a response. Workflows do not
support templating, branching, loops, retries, parallel steps, nested
workflows, globbing, remote profile loading, or snapshots.

Response bodies, parsed documents, and raw headers are not retained between
steps. Only bounded scalars needed by later steps stay in memory, until the
destination step consumes them or the invocation ends. APIWeave does not
persist those values or include them or the complete dynamic request target
in diagnostics or result representations. Responses and queries can contain
sensitive data. Bind only data intended for the destination service, which
may log query parameters. APIWeave cannot detect every secret.

## Pagination

Use `--paginate FILE` on an authorized HTTP or HTTPS endpoint. Choose
`apiweave-pagination-v1` for cursor pagination or
`apiweave-offset-pagination-v1` for offset-and-limit pagination. The definition
is strict JSON, limited to 128 KiB, and must contain exactly the fields shown
for its schema. `profile` names a local `apiweave-request-v1` GET profile.
Relative paths resolve against the pagination definition's directory. Both
files are validated before the first request. Set `max_pages` to an integer
from 1 to 8. Booleans do not count as integers.

### Cursor pagination

```json
{
  "schema": "apiweave-pagination-v1",
  "profile": "request-items.json",
  "cursor_param": "cursor",
  "cursor_pointer": "/next_cursor",
  "max_pages": 5
}
```

`cursor_param` must be a nonempty query parameter name without `=`,
control or format characters, invalid Unicode, or a recognized credential-like
name. It must not match any static parameter name, including names decoded
from the profile URL query. The collision check is case-sensitive and checks
both `&` and `;` as URL query separators. The cursor reserves one of the 32
explicit query entries. The encoded request target remains limited to 8 KiB.

The first request uses only the profile's static parameters. On each page,
APIWeave validates the complete JSON response, renders its structure, and
resolves `cursor_pointer` against the complete document. The empty pointer
selects the root. A cursor can be a string up to 1024 UTF-8 bytes or a signed
64-bit integer. Invalid Unicode, control or format characters, unsupported types,
missing JSON, and unresolved pointers fail the page.

`null` and `""` explicitly end the collection. Otherwise each continuation
appends one encoded cursor to the original static target, preserving static
order and repeats. APIWeave rejects repeated encoded cursors and does not
support cursors that must be sent in a header or body. The final allowed page
still validates its cursor. Cursors can contain sensitive data. Use only cursor
data intended for the configured service, which may log query parameters.

### Offset pagination

```json
{
  "schema": "apiweave-offset-pagination-v1",
  "profile": "request-offset-items.json",
  "offset_param": "skip",
  "limit_param": "take",
  "start_offset": 0,
  "page_size": 2,
  "items_pointer": "/items",
  "total_pointer": "/totalResults",
  "max_pages": 3
}
```

The definition owns both query parameters. Their names must be distinct and
follow the same name and collision rules as `cursor_param`. Leave them out
of both the profile's explicit parameters and its URL query. Offset pagination
reserves two of the 32 explicit query entries. Each request appends the offset
first and the limit second to the original target, preserving all other static
entries, their order, and any repeated names.

`start_offset` is an integer from 0 to 9223372036854775807, and `page_size`
is an integer from 1 to 1000. The first request uses `start_offset`; subsequent
requests add one `page_size` per page. The limit always equals `page_size`.
APIWeave checks the largest scheduled offset and its encoded 8 KiB request
target limit before networking.

Both JSON Pointers are required and resolve against the complete validated
JSON document. `items_pointer` must select an array. `total_pointer` must
select a nonnegative signed 64-bit integer that stays the same across all pages.
At each offset, the array length must equal
`min(page_size, max(total - offset, 0))`. This permits a partial last page
and requires an empty array when the collection is empty or the starting
offset is at or beyond the total. Changed totals and inconsistent lengths
fail the page, including on the final allowed page.

The run reaches `end of collection` when the requested offset plus the
returned count reaches or exceeds the reported total. If the last allowed
page is valid but falls short of that end, the run reports `page limit reached`.
An end reached from a nonzero starting offset only describes the requested
range. Stable totals and valid lengths do not guarantee a consistent server
snapshot, correct ordering, or unique records in a mutable collection.

### Shared limits and results

The method, scheme, authority, path, and headers stay fixed for the run.
APIWeave does not follow redirects, response-provided URLs, or `Link` headers.
The existing HTTP request-target and transport checks still apply, including
TLS certificate and hostname verification for HTTPS, HTTP framing validation,
and bounded response reads.
It inspects pages individually and retains only bounded continuation state,
without storing or aggregating collection records.

`PAGINATION SUMMARY` reports completed and failed pages when stdout is
writable. A page counts as complete after rendering, flushing stdout, and
validating continuation or termination. A buffered stdout write failure
fails the current page before any subsequent request, for either schema.
Both `end of collection` and `page limit reached` exit `0`; reaching the limit
does not confirm that the collection is complete. Runs stop on the first
failure with exit `1`, preserving earlier output. Invalid arguments or
configuration exit `2` before networking. Page and continuation diagnostics omit
query values and request paths. A failed diagnostic blocks subsequent requests
without changing the outcome of a completed page.

Each optional control can appear once: `--timeout` (0.1–60 seconds per socket
operation, default 10), `--max-response-size` (1–16 MiB per page, default 1),
`--depth` (0–10, default 2), and `--max-items` (1–1000 per array, default 10).
Display limits apply to every page without affecting validation or
continuation. The timeout does not bound DNS resolution or total elapsed time.
Pagination accepts no other options, including request overrides, CLI
credential headers, custom CA bundles, JSON Pointer display selection, raw
body or header display, snapshots, and exports.

### Local demonstration

Use the repository checkout as your working directory, or the root of a source
distribution that includes both examples. Install APIWeave in a virtual
environment as in [Quick Start](#quick-start). If you already installed the
matching wheel, use the environment that provides its `apiweave` command.

From that source directory, start the synthetic API in one terminal:

```bash
python examples/pagination_fixture.py
```

Leave the fixture running in the first terminal. In a second terminal, change
to the same checkout or source directory. Activate the virtual environment
created during installation (shown here as `.venv`), then run:

```bash
source .venv/bin/activate
apiweave --paginate examples/pagination-items.json --depth 1 --max-items 1
apiweave --paginate examples/pagination-offset-items.json --depth 1 --max-items 1
```

The fixture listens on `127.0.0.1:8765`. The cursor run reports two pages
completed. The offset run reports three, with a partial last page. Both report
`end of collection`. Set `max_pages` to `1` in a copy of either definition
beside its profile to see one completed page and `page limit reached`. Stop the
fixture with Ctrl+C.

### Optional UK Parliament example

This example shows how an operation moves from API documentation to a
reusable request and then to pagination. The HTTP commands contact the public
UK Parliament Members API. Use the [loopback demonstration](#local-demonstration)
to practice without contacting it.

1. **Understand and select the operation (offline).** With a local copy of the
   [UK Parliament Members API specification](https://members-api.parliament.uk/swagger/v1/swagger.json),
   use `--openapi` with `--openapi-method GET` and
   `--openapi-path /api/Location/Constituency/Search`. Review `searchText`,
   `skip`, and `take` (documented maximum: `20`).
2. **Prepare the profile (offline).** Save the definition below as
   `request-parliament-constituencies.json`. Alternatively, use the same
   operation selection with [profile generation](#generate-a-request-profile-from-openapi),
   `--base-url https://members-api.parliament.uk`, and `--param searchText=London`.
   Leave `skip` and `take` out of the profile so the pagination definition can set them.

   ```json
   {
     "schema": "apiweave-request-v1",
     "request": {
       "method": "GET",
       "url": "https://members-api.parliament.uk/api/Location/Constituency/Search",
       "params": [["searchText", "London"]]
     }
   }
   ```

3. **Review and execute one request (public HTTPS).** Read the profile and
   confirm the method, host, path, and `searchText=London`. This illustrative
   command executes it and limits the structural display to the `items` subtree:

   ```bash
   apiweave --profile request-parliament-constituencies.json --json-path /items --max-items 2
   ```

4. **Reuse the profile for pagination (public HTTPS).** Copy the offset
   definition above beside the profile, set its `profile` field to
   `request-parliament-constituencies.json`, and run `apiweave --paginate FILE`
   with that definition. Keep `skip`, `take`, `/items`, and `/totalResults`.
   Check whether the summary says `end of collection` or `page limit reached`.
5. **Compare saved observations (offline after capture).** Pagination does not
   save snapshots. For an eligible single GET, use `--save-response` instead
   of pointer selection, then compare two captures with `--compare-responses`.
   See the [loopback snapshot example](#general-purpose-response-snapshots) for
   the complete sequence. Confirm both captures came from the intended target;
   general-purpose snapshots do not record the destination.

#### Previously verified Parliament results

On December 27, 2026, the AW1810 practical evaluation installed the verified
v1.18.0 wheel with `pipx` on Fedora using Python 3.15.3. It successfully generated
the request profile offline from the official OpenAPI 3.0.4 specification and
tested offset pagination with `searchText=London`:

| Page size | Maximum pages | Observed pages | Stop reason |
| --- | --- | --- | --- |
| 2 | 3 | One page with two entries | `end of collection` |
| 1 | 3 | Two pages with one entry each | `end of collection` |
| 1 | 1 | One page with one entry | `page limit reached` |

All four requests returned HTTP 200 with `Content-Type: application/json`.
No pages failed. These results verify interoperability for this operation and
search. They do not establish compatibility with other Parliament endpoints or
offset APIs. The specification does not guarantee APIWeave's exact count,
stable total, or termination requirements.

## Manual demo requests

Select one operation per invocation:

```bash
python apiweave.py --request jsonplaceholder-post
python apiweave.py --request postman-echo
python apiweave.py --request postman-echo --param "topic=API testing" --param "level=beginner"
python apiweave.py --request postman-echo-post --json '{"topic":"API testing"}'
```

- [`jsonplaceholder-post`](https://jsonplaceholder.typicode.com/guide/):
  GET `https://jsonplaceholder.typicode.com/posts/1`.
- [`postman-echo`](https://learning.postman.com/docs/developer/echo-api/):
  GET `https://postman-echo.com/get?demo=apiweave`.
- [`postman-echo-post`](https://learning.postman.com/docs/reference/developer-resources/echo-api):
  POST `https://postman-echo.com/post` with `Content-Type: application/json`.

Both Postman Echo operations remove the top-level `headers` field from the
response JSON before display.

Only `postman-echo` accepts `--param`. The built-in `demo=apiweave` stays in the
query. Each argument splits at the first `=`. Keys start with an ASCII letter
and contain at most 32 ASCII letters, digits, underscores, or hyphens. Keys
must be unique ignoring case, and `demo` is reserved. Values may be empty and
may include spaces, Unicode and URL punctuation. Control characters, Unicode
format controls and invalid Unicode are rejected. The limits are eight added
parameters and 1,024 encoded query bytes, including `demo=apiweave`.

For added parameters, stderr shows names only. Credential-like names such as
`api_key`, `access_token` and `password` are blocked as a precaution. This filter
cannot prevent disclosure: values are sent to Postman Echo and may appear in
its JSON response. Use only non-sensitive demonstration values.

For POST, both the raw UTF-8 argument and the serialized UTF-8 body must be
at most 4,096 bytes. The JSON must be an object; nested objects and arrays are
allowed. Duplicate keys, non-finite numbers, invalid Unicode and JSON nested
beyond the parser or serializer limits are rejected. The same credential-name
filter checks object keys at every depth. It checks known names only and does
not inspect values for secrets.

JSON decimal and exponent-form numbers are parsed using Python's standard
floating-point representation. Finite values may be rounded or underflow during
parsing and serialization. Non-finite values and overflow to infinity are
rejected. APIWeave is not intended for precision-sensitive numeric data.

Stderr reports the submitted body size without printing keys or values.
APIWeave does not cache or save the submitted body separately. Postman Echo
receives and reflects submitted data, and CLI arguments may be visible through
shell history and process inspection. Use only synthetic, non-sensitive data.

Success writes two-space-indented JSON to stdout. Response text is escaped for
safe terminal display. Stderr shows the fixed request identity and automatic
response metadata. The duration runs from connection setup through the body read
or early stop. The decoded byte count measures the complete body before JSON
parsing and filtering. It is unavailable when the body was skipped or incomplete.
A failure before response headers arrive has no HTTP metadata.

Only the documented operations are available. The mode accepts no custom URLs,
methods, headers, credentials, or file-based request bodies. It does not follow
redirects, retry requests, discover endpoints, traverse links, write to the
PokéAPI cache, or save snapshots automatically.

Manual mode requires direct HTTPS and does not use environment proxies or
`.netrc`. TLS certificate and hostname verification stay enabled. The CA bundle
uses the Requests default or the `REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE` override.
The 10-second socket timeout applies to each connection attempt and to socket
read inactivity. It does not set a total deadline or bound DNS resolution.

The client requests uncompressed responses and rejects other content encodings.
It reads at most 64 KiB plus one byte to detect oversize, and caps formatted JSON
at 512 KiB. Non-2xx statuses, transport failures, incomplete responses, oversized
bodies or output, unsupported encodings, and invalid JSON produce errors on
stderr and leave stdout empty. HTTP error and redirect bodies are skipped.

The demo transport applies the same informational response and framing checks
as `--url`. APIWeave checks each chunk's data separator in addition to the final
CRLF blank line, with or without trailers.

### Response snapshots

```bash
python apiweave.py --request postman-echo --param "topic=API testing" --save-response echo-get.json
python apiweave.py --request postman-echo-post --json '{"topic":"API testing"}' --save-response echo-post.json
```

`--save-response` works with all three demo operations and with general-purpose
`GET` requests made with `--url` or a headerless `--profile` GET. A snapshot is a
processed JSON record, not a raw HTTP capture or a PokéAPI evolution export.
It contains `schema` (`apiweave-response-v1`), `apiweave_version`,
`operation`, `metadata`, and `response`. For demo operations, the `response`
value matches the JSON on stdout, including removal of top-level Echo headers.

`metadata` records the source (`HTTP`), method, status, standard reason phrase,
media type, duration in milliseconds, and decoded byte count. The byte count
measures the body before parsing and filtering. An unavailable media type is
`null`, and an unknown status phrase is empty. The snapshot adds no separate
request body, headers, parameters, or effective URL. Echoed queries, URLs,
and JSON can still appear in `response` and will be persisted. Credential-name
filtering does not guarantee confidentiality. Use only synthetic data.

Choose a destination that meets the
[new-file publication requirements](#new-file-publication-requirements).
Before sending the request, APIWeave checks that the parent directory exists
and the filename is available. The filesystem and permission checks run at
publication time. Publication atomically links the fully written file without
replacing existing paths, including symbolic links. The snapshot has mode
`0600` or stricter. The complete UTF-8 snapshot, including metadata and the
final newline, must fit in 512 KiB. It is never truncated.

Demo requests keep their JSON on stdout if publication fails after a valid
response. The error goes to stderr and the command exits `1`. A preflight
failure also exits `1`, before a request is sent. Temporary files are cleaned
up on success or failure. A cleanup error warns that artifacts may remain; a
snapshot already saved still counts as a success.

### General-purpose response snapshots

With the [loopback fixture](#local-demonstration) running, capture two separate
observations of the same endpoint. The two `--profile` commands send HTTP;
the read and comparison use only the saved files.

Publication requires an identifiable local Linux ext4, Btrfs, XFS or tmpfs
mount. The default temporary directory may use an unsupported filesystem.
Choose an existing parent you can read, write and search, owned by you or root.
If group- or world-writable, it must have the sticky bit. Check its filesystem
type and continue only if it meets the
[publication requirements](#new-file-publication-requirements):

```bash
publication_parent=/dev/shm  # Example only; replace with a suitable absolute path.
findmnt -no FSTYPE --target "$publication_parent"
```

Create a private temporary directory under the checked parent. This block
removes both snapshots and the temporary directory on exit.

```bash
(
  set -eu
  snapshot_dir=$(mktemp -d -- "$publication_parent/apiweave-snapshots.XXXXXXXX")
  trap 'rm -f -- "$snapshot_dir/before.json" "$snapshot_dir/after.json"; rmdir -- "$snapshot_dir"' EXIT
  apiweave --profile examples/request-items.json --save-response "$snapshot_dir/before.json"
  apiweave --profile examples/request-items.json --save-response "$snapshot_dir/after.json"
  apiweave --read-response "$snapshot_dir/before.json"
  apiweave --compare-responses "$snapshot_dir/before.json" "$snapshot_dir/after.json"
)
```

The fixture serves the same JSON both times. Timing metadata may differ.
For a comparison with known response changes, use the bundled pair in
[Everyday command reference](#everyday-command-reference).

Saving is opt-in and prints a warning first: the complete response JSON,
including its values, is persisted and may contain sensitive information.
Nothing in the response is sanitized or anonymized.

- **Eligible requests**: `GET` only, with `--url` or a headerless
  `--profile` request. `--param` (for `--url` requests), `--show-body`,
  `--show-headers`, `--depth` and `--max-items` may be combined with it
  (profile parameters come from the profile file), and the usual
  `--timeout`, `--ca-bundle` and `--max-response-size` controls
  apply. Other methods, `--header`, `--header-env`, `--json-path`,
  `--headers-only`, a repeated `--save-response`, and profile-defined custom
  headers exit `2` before any network activity.
- **Eligible responses**: a `2xx` status other than `206`, exactly one valid
  JSON `Content-Type` field (`application/json` or `+json`, parameters such as
  `charset` allowed), and a nonempty body that is strictly validated UTF-8
  JSON. Any JSON root type is saved, including `null`, `true`, `false`, arrays
  and scalars. An HTTP error, redirect, `206`, empty body, non-JSON body,
  invalid JSON or over-deep JSON exits `1` and writes no snapshot. A missing,
  invalid, repeated or malformed `Content-Type` field also prevents a
  snapshot, even when the body is valid JSON. A comma-combined media type such
  as `application/json, text/plain` is malformed. Commas inside a quoted
  parameter value, such as `profile="a, b"`, are valid. Spaces and horizontal
  tabs around the media type and before or after `;` are accepted.
- **Limits**: the decoded body may be at most 64 KiB and the complete snapshot
  at most 512 KiB, including metadata and the final newline. These are snapshot
  limits and are stricter than live ingestion: `--max-response-size` accepts up
  to 16 MiB, and a larger valid response still displays normally but is not
  saved. Snapshots are never truncated.
- **Complete parsed document, bounded display**: the snapshot holds the
  complete parsed JSON document in APIWeave's own formatting. It is not a
  byte-identical copy of the original response. Whitespace is not preserved;
  key order follows the parsed document. Numbers use Python's standard
  floating-point parsing, so rounding or underflow can change how a value is
  written. Non-finite and
  overflowing numbers are rejected, never saved. Terminal output stays
  structural and bounded, so the file can hold far more than the screen shows.
  With `--show-body`, stdout is still limited to 512 KiB of formatted JSON.
- **Destination and exit statuses**: preflight checks that the parent
  directory exists and the filename is available. A preflight failure exits
  `1` before sending the request. At publication time, APIWeave checks the
  filesystem, ownership, effective permissions and sticky bit under the
  [new-file publication requirements](#new-file-publication-requirements).
  Publication can fail after the HTTP request has already been sent. The
  final atomic link never overwrites an existing path, even if a competing
  writer claimed it after preflight. A save failure exits `1` with a diagnostic
  on stderr and publishes no snapshot. A diagnostic failure can also exit `1`
  after a completed snapshot was saved. Temporary files are removed unless
  a cleanup warning reports otherwise. Stdout keeps its ordinary content:
  the structural report by default, the body with `--show-body`, or JSON
  for demo requests.
- **Operation identity**: every such snapshot records the reserved operation
  `url-get`. The request URL, query parameters, request headers, response
  headers, environment variable names and credential values are never stored
  as metadata. Because targets are not recorded, a comparison involving a
  `url-get` snapshot warns that you must confirm both responses came from the
  intended target. Response values can still echo query data or credentials a
  server returns, so use synthetic data.
- **Compatibility**: the file uses the same `apiweave-response-v1` schema and
  reader validation as demo snapshots, and older snapshots remain readable.

### Offline snapshot analysis

```bash
python apiweave.py --read-response echo-get.json
python apiweave.py --compare-responses echo-get.json echo-post.json
```

These are standalone modes. They accept regular UTF-8 `apiweave-response-v1`
JSON files up to 512 KiB each, including snapshots from APIWeave v0.7.0.
Malformed JSON, duplicate keys, non-finite numbers, invalid metadata, and
responses nested more than 512 levels deep are rejected. The commands do not
modify input files or contact a server.

Reading shows HTTP metadata and the response's root type. Objects list
immediate field names and types; arrays show their length. Comparisons list
metadata changes separately and warn when the operations differ. Object key
order is ignored, but arrays are compared by index, so inserting or moving an
item can produce several differences. An added or removed subtree appears
once, at its root.

Response changes show paths and types without printing response values. Paths
use quoted JSON Pointer notation: `""` is the response root, `/` separates
segments, `~1` represents a slash in a key, and `~0` represents a tilde.
Numbers use standard Python floating-point parsing; for example, `1` and
`1.0` compare equal, and rounding or underflow can hide numeric differences.
Booleans are distinct from numbers.

Field names and metadata can still contain sensitive information. Reports
escape untrusted text and explicitly mark incomplete output when the 256 KiB
report limit is reached. A completed command exits `0`, even when differences
exist or the report is truncated. Input errors exit `1`; invalid option
combinations exit `2`.

`--read-response` retains that summary when none of `--json-path`, `--depth`,
or `--max-items` is supplied. Any of these options requests the structural
tree described below, while keeping the snapshot metadata. Pointers start at
the stored `response`, not the snapshot envelope:

```bash
python apiweave.py --read-response examples/response-before.json --json-path /items/0
python apiweave.py --read-response examples/response-before.json --json-path '' --depth 0
```

Snapshot comparison is unchanged: it always compares whole stored responses
and does not accept navigation or depth. To compare selected subtrees of
plain JSON documents, use `--compare-json` described next.

## Offline JSON comparison

```bash
python apiweave.py --compare-json examples/document.json examples/document-after.json
python apiweave.py --compare-json examples/document.json examples/document-after.json --json-path /data
python apiweave.py --compare-json examples/document.json examples/document.json
```

`--compare-json` compares any two local JSON documents: objects, arrays,
strings, numbers, booleans, or null. Both files are validated completely
before the comparison starts. The report lists every difference with its
quoted JSON Pointer path, always relative to the document root:

```text
OFFLINE JSON COMPARISON
Selected path: ""
JSON changes:
Changed "/data/0/details/pages" (number)
Removed "/data/1/available" (boolean)
Added "/data/1/details/translator" (string)
Added "/meta/license" (string)
Changed "/meta/total" (number)
Added "/notes" (null)
```

Object key order is ignored, but arrays are compared by index, so inserting
or moving an item can produce several differences. An added or removed
subtree appears once, at its root. Differences are listed in deterministic
order: object keys are sorted, and array entries keep their index order.
Changed scalars are shown as paths and types only, never as values.
Booleans are distinct from numbers, while `1` and `1.0` compare equal.
Standard Python floating-point parsing applies, so rounding or underflow can
hide numeric differences. Identical selections report `No differences.`

With `--json-path POINTER`, both documents are first navigated to the
selected value, and the pointer must resolve in both files. The empty
pointer `''` selects the root explicitly. Displayed paths keep the full
prefix from the document root, even inside a selected subtree:

```text
OFFLINE JSON COMPARISON
Selected path: "/data"
JSON changes:
Changed "/data/0/details/pages" (number)
Removed "/data/1/available" (boolean)
Added "/data/1/details/translator" (string)
```

Pointer syntax, escaping rules, and the mutual exclusivity of modes follow
the JSON Pointer rules described in the next section. `--depth` is not
accepted with either comparison mode.

Each document must be a regular local UTF-8 JSON file of at most 512 KiB,
nested at most 512 levels. Duplicate object keys, non-finite numbers,
malformed JSON, and invalid UTF-8 are rejected in both files, including
outside a selected subtree. Reports are limited to 256 KiB and explicitly
mark incomplete output. Neither input file is modified, and no cache,
export, or network request is made. A completed comparison exits `0`, even
when differences exist or the report is truncated. Unreadable or invalid
documents and pointers that do not resolve in both files exit `1` without
partial output; invalid option combinations exit `2` before input is read.
One parsing exception: `--compare-json` and `--compare-responses` expect
exactly two filenames, so the argument parser can consume option-looking
tokens such as `--limit` as filenames when they directly follow the option.
The resulting exit status depends on the parsed invocation and the input
files. Supply both filenames before additional options, and use explicit
relative paths such as `./--limit` for filenames that start with a dash.

Field names and displayed pointers can contain sensitive information.
Reports escape untrusted text and never deliberately print scalar values,
but sharing reports still deserves fictional or sanitized inputs.

## Offline JSON inspection and navigation

```bash
python apiweave.py --read-json examples/document.json
python apiweave.py --read-json examples/document.json --json-path /data
python apiweave.py --read-json examples/document.json --json-path /data/0 --depth 1
python apiweave.py --read-json examples/document.json --json-path '' --depth 0
python apiweave.py --read-json examples/document.json --json-path /meta/source~1name
```

Any JSON root type is supported. Reports show the selected path, types and
container sizes, not scalar contents. Object keys are sorted; array entries
keep their index order. Large arrays render compactly with the omission marker
described below. Paths remain relative to the original document root
(or stored response), even when display depth starts at a selected subtree.
For `/data/0 --depth 1`, the example report is:

```text
OFFLINE JSON INSPECTION
Selected path: "/data/0"
Root: object (5 fields)
  "/data/0/available": boolean
  "/data/0/details": object (3 fields)
    ... (depth limit; 3 children not shown)
  "/data/0/id": number
  "/data/0/tags": array (2 items)
    ... (depth limit; 2 children not shown)
  "/data/0/title": string
```

### JSON Pointer rules

`--json-path` uses RFC 6901 string notation, not JSONPath:

- `''` selects the root. `/` selects an object key whose name is empty.
- `/data/0` selects index `0` of the `data` array.
- `~1` represents `/` in a key; `~0` represents `~`. For example,
  `/meta/source~1name` and `/meta/edition~0code`.
- Object keys remain literal: `/meta/0` selects key `"0"`, not an array index.
  Keys such as `"01"` are also valid object keys.
- Array indices use ASCII decimal digits without leading zeros, except `0`.
  Negative indices, `+0`, `01`, empty indices and `-` cannot select array entries.
- Invalid escapes are rejected. `~01` decodes once to the literal key `~1`.
- URI fragments (`#/data`), percent-decoding, wildcards, regular expressions,
  automatic discovery and executable queries are not supported.

Quote pointers containing shell-special characters. Pointers and filenames can
also use `--json-path=VALUE` and `--read-json=FILE` when needed.

### Depth, item limits and safety

Display depth defaults to `2`, with a maximum of `10`; `0` shows only the
selected root type and size. Nonempty containers at the boundary explicitly
state how many immediate children are not shown. Empty containers need no marker.
When rendering reaches an array, at most `--max-items` entries (default `10`,
maximum `1000`) are shown, followed by a line stating exactly how many items
were not shown, provided the remaining report budget fits that line. Object
keys are not capped by the item limit, though the depth limit and report
budget can still leave individual keys or entries unshown. Depth omission,
item omission and byte-limit truncation have different markers, so display
truncation is distinguishable from missing data. JSON Pointer navigation
resolves against the complete parsed document and is independent of display
truncation. This is independent of validation: the entire input must pass
strict JSON validation and the **512-level nesting limit**, even for a shallow
display or a selected subtree.

Inputs must be regular local **UTF-8** files no larger than **512 KiB**.
Duplicate object keys, non-finite numbers (including overflowing floats),
malformed JSON and excessive nesting are rejected. Parsing also enforces the
**1,000,000-unit structural budget** described for `--url`, so a 512 KiB
document of minimum-size elements remains supported while pathological
width stays bounded. UTF-8 BOMs and UTF-16/32
input are not accepted. Filenames do not need a `.json` extension.
Standard Python floating-point parsing still applies; this is not a
precision-sensitive numeric inspection tool.

Reports are limited to **256 KiB**, including the final newline and the
explicit incomplete-report notice. Depth omission and byte-limit truncation
have different markers. No input is changed; no cache, export or network
request is made. These bounds are not comprehensive CPU or memory guarantees.

Each option may appear once. `--json-path` requires `--read-json`,
`--read-response`, `--compare-json`, `--url`, or `--profile`. Both `--depth`
and `--max-items` require `--read-json`, `--read-response`, `--url`,
`--profile`, `--workflow`, or `--paginate`. Invalid combinations, malformed
pointer syntax, invalid depth and invalid item counts exit `2` before input
is read. Invalid documents or unresolved pointers exit `1` without partial
stdout. Successful inspections, including depth-limited, item-limited or
byte-truncated reports, exit `0`.

The POST option `--json` is unchanged. Its existing `--j`, `--js` and `--jso`
abbreviations remain POST options. Existing `--rea`, `--read` and `--read-`
abbreviations still mean `--read-response`, not `--read-json`. The short
`--c`, `--co`, `--com`, `--comp`, `--compa`, `--compar`, `--compare` and
`--compare-` abbreviations still mean `--compare-responses`, not the newer
`--compare-json`.

Scalar response contents are not deliberately rendered. **Field names,
displayed pointers and snapshot metadata can still contain sensitive data.**
Pointer arguments can also appear in shell history and process listings.
Terminal escaping prevents control-character injection, not disclosure.
Use fictional or suitably sanitized inputs when sharing reports.

## Offline OpenAPI inspection

Save an OpenAPI document as a local JSON file, then run:

```bash
python apiweave.py --openapi petstore.json
python apiweave.py --openapi petstore.json --openapi-method GET
python apiweave.py --openapi petstore.json --openapi-path /pet/findByStatus
python apiweave.py --openapi petstore.json --openapi-method GET --openapi-path /pet/findByStatus
```

For the bundled `examples/openapi.json`, use `/species` in place of
`/pet/findByStatus` in either path filter. The fixture documents `GET /species`
and does not contain the Petstore operation (see [Offline examples](#offline-examples)).

```bash
python apiweave.py --openapi examples/openapi.json --openapi-method GET --openapi-path /species
```

`--openapi FILE` accepts OpenAPI 3.x JSON documents up to 10 MiB.

The overview covers declared servers, operations under `paths`, parameters,
request bodies, responses, security requirements, and a component index. The
index shows up to eight names per component group. Shared parameters appear
once per path; matching inline operation parameters are marked as overrides.
Large detail groups and overviews over 256 KiB (before terminal encoding)
are truncated. Details beyond the limits may be skipped, but the count still
covers all inline operations under `paths`. Characters the terminal cannot
encode are escaped.

With `--openapi-method` or `--openapi-path`, only matching operations appear.
Both filters can be used together; an operation must match both. The path must
match exactly as documented, including any `{placeholder}`. No wildcards are
applied. Standard method names match in any case; custom `additionalOperations`
names outside the standard set match exactly. Method names must start with an
ASCII letter, followed by at most 31 ASCII letters, digits, or `!#$&^_.+-`
characters. Specify the file and each filter at most once.

A path with at least one matching operation appears with its servers,
reference label and shared parameters. Reference-only and
metadata-only path items match no operations and are skipped whenever a filter
is active; unfiltered reports still list them. Filtered reports retain the
document header, servers, security lines, and component index. The matching
and total operation counts are calculated before display truncation.
`No matching operations.` is a successful inspection (exit `0`). Invalid or
repeated filter arguments exit `2` before the file is read and do not echo
filter values.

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

## Generate a request profile from OpenAPI

Inspect an operation in the synthetic catalogue, then generate a profile for
that exact documented path and method:

```bash
python apiweave.py --openapi examples/openapi-catalogue.json \
  --openapi-method GET --openapi-path '/products/{id}'

python apiweave.py --openapi examples/openapi-catalogue.json \
  --openapi-method GET --openapi-path '/products/{id}' \
  --base-url https://api.example.com/v1 --path-param id=42 \
  --param language=en --generate-profile request-product.json

cat request-product.json
```

Do not execute the generated `request-product.json` as written:
`api.example.com` is an illustrative destination. To practice execution
separately, use the [runnable loopback profile](#4-review-and-run-a-reusable-profile-loopback-http)
with the bundled fixture.

Generation is offline: no DNS lookups, HTTP requests, or reference resolution.
It requires one exact `GET` or `HEAD` operation and reads one local OpenAPI 3.0
or 3.1 UTF-8 JSON file up to 10 MiB. Duplicate JSON keys and ambiguous
operations are rejected. The supplied HTTP(S) base URL
may include a fixed base path, but no credentials, query, fragment, or server
variables. Documented servers are ignored. The selected path is appended to
that base; repeated slashes, dot segments, matrix parameters, and escapes of
anything outside URI-unreserved ASCII are rejected in literal paths.
After substitution, a templated path is rejected if it matches any other
concrete documented path, regardless of the methods that path declares.
Unreserved percent escapes compare equal to their literal characters.
This comparison does not rewrite the generated request path.

Supply every required path and query parameter explicitly. Repeat `--path-param`
for path values and `--param` for query values as needed. Operation-level
parameters override path-level parameters with the same name and location.
Optional parameters may be omitted; examples and defaults are never used.
The subset supports inline string, integer (ASCII digits with optional sign),
and boolean (`true` or `false`) schemas, simple path and form query serialization
(including their defaults). Path placeholders occupy whole segments and use
URI-unreserved ASCII names. Path values must also be nonempty URI-unreserved
ASCII (`A–Z`, `a–z`, `0–9`, `-`, `.`, `_`, `~`), excluding `.` and `..`.
Query pairs retain input order and values are stored as strings. The existing
request limits apply, including 32 query pairs and an 8 KiB encoded target.

Selected parameter schemas must be inline. APIWeave ignores schema `x-`
extension metadata and rejects unresolved references that affect construction.
Content-based parameters, arrays, objects, and `allowReserved: true` are
unsupported for supplied or required parameters.
APIWeave checks scalar syntax; it does not validate JSON
Schema constraints such as `enum`, `format`, `minimum`, `maximum`, `pattern`,
or composition. Operations must allow anonymous access under their effective
security declaration. Required headers, cookies, or request bodies are rejected.
Optional headers, cookies, and request bodies are omitted.

The validated `apiweave-request-v1` JSON file is limited to 128 KiB.
Publication follows the [requirements below](#new-file-publication-requirements).
Permissions are at most `0600`. Restrictive permissions and credential-name
screening do not guarantee that the profile contains no sensitive information.

### New-file publication requirements

Since v1.17.0, generated profiles, response snapshots, HTML exports and PokéAPI
JSON exports require a supported Linux filesystem. Choose an existing destination
directory and a new filename. The directory must be readable, writable and
searchable by the current user, and owned by that user or root. A group- or
world-writable directory must have the sticky bit.
Publication requires Linux directory-descriptor operations and an identifiable
local ext4, Btrfs, XFS or tmpfs mount. APIWeave reads mount IDs from the held
directory descriptors via `/proc/self/fdinfo` and checks `/proc/self/mountinfo`.
The staging directory must be on the same mount as the destination.
Other filesystems, unavailable mount information and unsupported platforms
fail without publishing a file.

Publication and inherited POSIX ACL behavior were tested on real tmpfs and
XFS. Ext4 and Btrfs admission was tested with mocked mount metadata only.

On these filesystems, the kernel enforces sticky-directory rules and bounds
named-user and group POSIX ACL access by the group mode bits. Creation modes
also bound inherited ACL access. APIWeave does not remove or modify ACLs.

APIWeave holds the destination and verified private staging directories open
through publication. It creates the staging file exclusively and hard-links
it into the held destination directory only after a successful write and close.
The link fails if another writer already claimed the filename, even with a
symlink. Cleanup removes the staging file through its directory descriptor.
If cleanup cannot verify the staging directory, it leaves that name alone
and warns that staging artifacts may remain. Admission relies on trustworthy
kernel mount information in `/proc`. These guarantees exclude privileged
changes, arbitrary filesystem changes made by the same user, and compromised
filesystem implementations.

## Offline HTML inspection

```bash
python apiweave.py --html examples/page.html
```

`--html FILE` accepts one regular local file up to 10 MiB. The report shows the
title, document language, encoding, meta tags, H1–H6 headings in document
order, link text and declared destinations, form attributes and field names/types,
table structure, and counts of semantic elements such as `nav` and `main`.
It also counts paragraphs, images and scripts.

The declared encoding comes from the first reported `meta charset` or legacy
`http-equiv="content-type"` charset declaration. The detected encoding is the
one Beautiful Soup used to decode the bytes. Its heuristics consider byte-order
marks, declarations and fallback encodings. Missing, unknown or incorrect
declarations may still produce a report, sometimes with garbled text. The
report flags replacement characters inserted by the decoder when Beautiful
Soup reports them. A literal `�` already in the document is ordinary text.
A file containing only a recognized UTF-8, UTF-16, or UTF-32 byte-order mark
reports that encoding; for a zero-byte file the encoding is unavailable.
If Beautiful Soup cannot decode or parse the document, the command exits `1`
with an error on stderr.

The report shows form `action`, `method` and `enctype` as declared, without
inferring defaults. It lists `input`, `select`, `textarea` and `button`
controls, including controls linked to a form by a matching `form` ID.
Field values and control contents, including textarea text, are omitted.
Elements inside controls contribute to structural totals but do not get detail
entries. The report notes when the totals include entries omitted from detail.
Other text, metadata and declared URLs can themselves contain sensitive data.
Link and form destinations stay relative if declared that way.

Tables show captions, `th` text, row counts, and the maximum number of cells
in any one row. Each table counts its own rows; nested tables are reported
separately. `rowspan` and `colspan` do not expand the counts into a grid.
Beautiful Soup uses Python's built-in `html.parser`; malformed markup is
handled on a best-effort basis, and the parsed structure can differ from a
browser's. Empty or sparse documents can still produce a report.

Untrusted text is escaped for terminal display. Long labels and large detail
groups can be shortened, and reports are capped at 256 KiB before terminal
encoding, with a truncation notice. Inspection does not modify inputs, create
cache files, send requests, load resources, run scripts, follow links, or
submit forms.

### Structured HTML extraction

```bash
python apiweave.py --html examples/page.html --select 'main h2'
python apiweave.py --html examples/page.html --select 'nav a' --attr href
python apiweave.py --html examples/page.html --tables
```

Extraction replaces the overview. `--select` accepts one CSS selector of up
to 1,024 characters. It reports matches in document order, joining stripped
text chunks with spaces. `--attr` accepts one HTML attribute name of up to
128 characters, regardless of case. Attribute values are taken from the
parsed document; relative URLs stay relative. Missing attributes and empty
values have distinct labels. No matches is a successful result.

Selectors run on a copy that omits form controls and their descendants, so
selectors that test children, siblings, or positions see that filtered tree.
If the filtered tree exceeds 256 nested elements, `--select` exits `1` before
matching. This depth limit applies only to selector extraction.
Matching uses Beautiful Soup's parsed HTML and supported CSS selectors;
it does not use a browser's rendered page and has no execution timeout.
Invalid selectors and option combinations exit `2` before the file is read.
Document errors exit `1`.

`--tables` lists direct rows and cells in source order, preserving `th` and
`td`, empty cells and rows, and differing row lengths. Nested tables have
their own entries; their text is omitted from containing cells and captions.
Declared `colspan` and `rowspan` are shown without expanding cells, filling
gaps, or reconstructing a layout grid. Rows must be direct children of the
table or of one of its direct `thead`, `tbody`, or `tfoot` groups.

Extraction uses the same local-only behavior and file and report limits as
inspection. Report truncation is marked and still exits `0`.

### Export HTML extraction

```bash
python apiweave.py --html examples/page.html --select 'main h2' --output headings.json --format json
python apiweave.py --html examples/page.html --select 'nav a' --attr href --output links.csv --format csv
python apiweave.py --html examples/page.html --tables --output tables.json --format json
python apiweave.py --html examples/page.html --tables --output books.csv --format csv
```

Specify both `--output` and `--format` once. The format is explicit; filename
extensions are not used to select it. Export leaves stdout empty. Status,
decoding warnings, and errors go to stderr. Without the export options, the
normal terminal report appears.

- **Selector JSON:** `attribute` is the attribute requested or `null` for text
  extraction. `matches` lists `tag` and `value` in document order. A missing
  attribute is `null`; an empty value is `""`. No matches gives an empty list.
- **Selector CSV:** columns are `tag`, `value`, and `missing_attribute`. An
  empty value has `missing_attribute=false`; a missing attribute has a blank
  value and `missing_attribute=true`. No matches gives just the header.
- **Table JSON:** `tables` lists tables in source order, including nested
  tables as separate entries. Each has a `caption` and `rows`; each row is
  an array of cells with `tag` (`th` or `td`), `text`, `colspan`, and `rowspan`.
  Undeclared captions and spans are `null`; declared spans stay as strings.
  Empty and uneven rows are preserved. No tables gives an empty list.
- **Table CSV:** one CSV row per source row. It contains cell text only, with
  no added header or caption and no cell types. Exactly one table is required,
  with at least one row, the same nonzero cell count in every row, and no
  declared spans. Empty cells are allowed. Use JSON for multiple or nested
  tables, irregular rows, spans, or structural metadata.

CSV uses UTF-8, comma separators, CRLF line endings, and quoted fields. To
reduce spreadsheet formula injection, every field starting with `=`, `+`,
`-`, `@`, their full-width variants, whitespace, or a control or format
character gets a leading apostrophe. Other characters are kept. Spreadsheet
importers may show or strip the apostrophe, auto-convert values, or change
their treatment on re-save. Import untrusted CSV as text if the importer
supports it. JSON preserves extracted values without this transformation.

The complete UTF-8 file, including syntax and line endings, must fit in
512 KiB. Export uses full extracted values instead of shortened terminal
previews. An oversized export, unsupported table CSV, or a write failure
exits `1` without publishing a partial file. The destination must meet the
[new-file publication requirements](#new-file-publication-requirements).
Existing files and symlinks are never replaced. Exported files have mode
`0600` or stricter. Export uses the same offline extraction rules, including
control exclusion and the selector depth limit.

## Offline website metadata inspection

Run `--metadata TYPE FILE` on its own. These commands read synthetic local files:

```bash
apiweave --metadata robots examples/robots.txt
apiweave --metadata security examples/security.txt
apiweave --metadata llms examples/llms.txt
apiweave --metadata sitemap examples/sitemap.xml
apiweave --metadata sitemap examples/sitemap-index.xml
apiweave --metadata headers examples/headers.txt
```

The sitemap index example prints:

```text
OFFLINE WEBSITE METADATA INSPECTION
Document: sitemapindex
Entries: 1
Sitemap 1:
  loc: https://example.com/sitemap.xml
  lastmod: 2026-01-15

Documented metadata only. No requests sent.
```

- **`robots.txt`** ([RFC 9309](https://www.rfc-editor.org/rfc/rfc9309)):
  shows user-agent groups, declared `Allow` and `Disallow` rules (including
  empty rules), and `Sitemap` declarations. It ignores rules before the first
  user agent, nonempty rules that do not start with `/`, and unknown records.
  Comments, blank lines, and ignored records do not split groups. It does not
  evaluate crawler permissions for a URL.
- **`security.txt`** ([RFC 9116](https://www.rfc-editor.org/rfc/rfc9116)):
  shows recognized field syntax in source order, including repeated and
  extension fields. It preserves URI fragments, flags missing `Contact` and
  `Expires` fields, and classifies [RFC 3339](https://www.rfc-editor.org/rfc/rfc3339)
  expirations against UTC. Invalid or unrepresentable timestamps are labeled
  in the report. [OpenPGP](https://www.rfc-editor.org/rfc/rfc9580#section-7)
  cleartext envelopes are checked for structure and dash escaping is removed
  from the signed text. ASCII whitespace in the encoded armor data is ignored.
  Malformed or incomplete envelopes are rejected.
  Signatures are always labeled **unverified**; no signature, checksum, key or
  signer identity is verified.
- **`llms.txt`** ([llms.txt v2.1 proposal](https://llmstxt.org/), not a formal
  standard): shows a level-one ATX title, its blockquote summary, an optional
  standalone `Base URL: VALUE` before the sections, and level-two sections
  (including `Optional`) with plain-text paragraphs. Simple Markdown bullet
  links can include `: description` text. The Base URL and relative or absolute
  link destinations are displayed as declared, subject to report limits.
  Backtick and tilde fenced code blocks are skipped. Nested Markdown, reference
  links and complex link destinations are outside the supported subset.
  The example includes `Base URL: https://example.com/docs/` and reports
  `Description: Use these guides to learn the basics.` under `Guides`. Its
  `./start.md` link stays relative.
- **XML sitemap** ([Sitemaps protocol](https://www.sitemaps.org/protocol.html)):
  shows the entry count and direct fields from `urlset` or `sitemapindex`.
  It recognizes the standard Sitemaps Protocol namespace and accepts
  unnamespaced documents for compatibility.
  It shows `loc` and `lastmod`, plus `changefreq` and `priority` for URL
  entries. Extensions are ignored in the report. It does not validate the
  full schema, URLs, dates or host restrictions.
- **HTTP response headers** ([RFC 9110](https://www.rfc-editor.org/rfc/rfc9110),
  [RFC 9112](https://www.rfc-editor.org/rfc/rfc9112)): inspects one HTTP/1.0 or
  HTTP/1.1 header-only capture with CRLF or LF line endings. Use a status line
  such as `HTTP/1.1 200 OK`: the code must be three ASCII digits in `100`–`599`,
  and the space after it is required even if the reason phrase is empty.
  The block can end at EOF or with one blank terminator. Bare CR, prohibited
  control characters, folded fields, bodies, and additional responses are
  rejected. The report shows protocol, numeric status, case-insensitive field
  counts, and security-related header presence.

The mode reads one regular file as UTF-8 (optional UTF-8 BOM). The four text
formats are limited to **512 KiB** each. Sitemaps are limited to **1 MiB**,
**32 element levels** (root at level 1), and **20,000 elements**, including
extension elements. The XML reader rejects unsupported encodings, NUL
characters, DTDs and custom entity declarations before parsing, and enforces
depth and count while parsing. It requires the linked Expat library to be
**2.7.2 or newer**. An older Expat blocks only sitemap inspection; check the
runtime version with `python -c 'from xml.parsers.expat import EXPAT_VERSION; print(EXPAT_VERSION)'`.

Reports escape terminal control characters and bound individual values and
the UTF-8 report body (**256 KiB** including the footer). These limits reduce
exposure but do not establish comprehensive CPU or memory guarantees.
Inspection performs no network operations, follows no declared resources
and does not write to the supplied file. Exit codes: `0` for an inspected
document (possibly with findings), `1` for an input or inspection error, and
`2` for invalid CLI use.

### HTTP header values

The header report displays only recognized forms of `Content-Type` (media type
without parameters), `Content-Length` (ASCII decimal text), and `Date`
(IMF-fixdate form). Repeated values for these fields are reported in order.
The reason phrase is withheld. All other fields, including cookies,
authentication headers, tokens and redirect locations, expose only names and
counts. This allowlist is not a general secret detector. Inspection does not
validate full HTTP semantics, parse a body, follow URLs, or assess security.

Excerpt from `python apiweave.py --metadata headers examples/headers.txt`:

```text
OFFLINE WEBSITE METADATA INSPECTION
Document: HTTP response headers
Protocol: HTTP/1.1
Status: 200
Header fields: 8 occurrences | 7 distinct names

Security-related header presence:
  content-security-policy: present
  content-security-policy-report-only: not present
```

In the field list, `set-cookie (2)` counts the two occurrences without
displaying their values.

## How the requests depend on each other

1. Request `https://pokeapi.co/api/v2/pokemon-species/` with `limit` and `offset`.
   Validate names and resource URLs from `results` in page order, up to the
   requested limit.
2. For each selected species, request its resource URL. Check that the
   response names the selected species, then read `evolution_chain.url`.
3. Request that evolution-chain URL. Traverse `chain` and each node's
   `evolves_to` list to build the family tree. Check that it contains the
   selected species. Show the tree before processing the next species.

APIWeave processes one page and never follows pagination links. A short page
processes the species it contains. An empty page reports that no species were
found and exits `1`. A failure stops the run; completed trees remain visible.
The maximum is one page request plus two requests per selected species, up to
41 HTTP requests at `--limit 20`. Cache hits reduce that count.

PokéAPI requests do not use `.netrc` credentials. Requests still honours
environment proxy and CA bundle settings.

APIWeave saves validated responses by request URL, including query parameters.
It reuses them for 24 hours to follow PokéAPI's fair-use policy. Cache files live
in `$XDG_CACHE_HOME/apiweave` if `XDG_CACHE_HOME` is an absolute path, or in
`~/.cache/apiweave` otherwise. Each stage reports `(HTTP)` or `(cache)`.
Mismatched details or chains are rejected before they are saved. If a cached
response fails validation, APIWeave fetches a fresh copy. Species sharing an
evolution-chain URL can reuse its validated response within the same run.

## Architecture

APIWeave is a single-command terminal application with seven flat modules.
`pyproject.toml` defines the setuptools build and `apiweave` console entry point;
`apiweave.VERSION` supplies the distribution and application version:

- `apiweave.py` — CLI entry point: argument validation, the PokéAPI workflow,
  bounded V1 and V2 workflows, cursor and offset pagination, general-purpose and
  demo requests, snapshot export, and terminal rendering.
- `openapi_reader.py` — offline OpenAPI 3.x reader with bounded parsing,
  filtering, and terminal-safe report rendering.
- `openapi_generation.py` — strict local OpenAPI 3.0/3.1 parsing and offline
  request construction for one explicitly selected operation.
- `response_snapshot.py` — strict local JSON and snapshot validation, JSON
  Pointer navigation, bounded structural reading, and offline comparison of
  snapshots and plain JSON documents.
- `request_profiles.py` — `apiweave-request-v1` request profile parsing:
  bounded file reading, strict JSON decoding, and field validation. Execution
  reuses the general-purpose request path; the module contains no HTTP logic.
- `html_reader.py` — offline HTML inspection, extraction, and bounded reports.
- `metadata_reader.py` — offline website metadata readers and bounded reports.

The general-purpose and fixed demo operations use Python's standard-library
`http.client` with a custom streaming response class. Its framing checks rely on
CPython's private response hooks for reading status lines and advancing chunks.
The PokéAPI workflow uses the `requests` package. The HTML reader uses
`beautifulsoup4` with the built-in `html.parser`. Reports are size-bounded and
escaped for terminal display.

## Testing and development

Run the regression suite with explicit unittest discovery:

```bash
python -m unittest discover -s tests -v
```

Lint and format checks use Ruff, a development tool that is not a runtime
dependency:

```bash
ruff check .
ruff format --check .
```

The direct runtime dependencies are declared in `requirements.txt`, with pinned
Requests and Beautiful Soup versions. The current source requires urllib3 2.8.0 or later within the 2.x series and Soup Sieve 3.0.2 or later below 5. These minimums follow upstream security fixes.
Setuptools reads the same file for distribution metadata using its beta dynamic
file directive. Keep it to PEP 508 requirements (and comments); if pip-only
options or directives are needed for coursework, switch to static project
dependencies and verify consistency between both files.
Setuptools is a build-time dependency; Ruff and the test suite are not needed
at runtime. Use an isolated environment for installation.

## Assignment and status

APIWeave began as Laboration 1, **Bygg ett verktyg som löser ett flerstegs-API**,
in Programming for Penetration Testers. The coursework was submitted on
21 December 2026 as [v1.8.1](https://github.com/Jontelicious/apiweave/releases/tag/v1.8.1).
Development from v1.9.0 is independent of that submission. The original demonstration remains supported on main; the submitted
tag is retained as a historical record, not a separately maintained edition.

The coursework demo uses [PokéAPI](https://pokeapi.co/v2). On 14 December 2026
the instructor clarified that a functioning alternative API demonstration is
sufficient when the code fulfils its documented purpose. The three-stage
PokéAPI workflow demonstrates the assignment's requirements: sequential
requests (subsequent requests use URLs obtained from preceding responses),
query parameters (`limit` and `offset`), JSON parsing, reuse of response data
across stages, and structured functions with `try`/`except` error handling
(see [How the requests depend on each other](#how-the-requests-depend-on-each-other)).
APIWeave does not retrieve the original school API flag.

## Changelog

### v1.18.0 — Bounded Offset Pagination

- `--paginate` accepts `apiweave-offset-pagination-v1` alongside the existing
  `apiweave-pagination-v1` cursor schema. Offset definitions own both query
  parameters and verify an exact item count and stable total on every page.
- Both schemas stop after at most eight requests and distinguish a natural end
  from the page limit. Page output is flushed before continuation so a buffered
  write failure prevents further requests and does not count the page as complete.
- The source distribution includes both definitions and profiles, plus the
  extended deterministic loopback fixture.

### v1.17.0 — OpenAPI-assisted Request Profiles

- AW1620: Generate an `apiweave-request-v1` file offline from an explicit
  `GET` or `HEAD` operation in local OpenAPI 3.0/3.1 JSON. Supply the base
  URL and supported path and query values. Execute separately with `--profile`.
- Validate effective operation security and supported scalar parameters.
  Reject templated operations whose resulting path collides with a documented
  concrete path. The source distribution includes the synthetic OpenAPI catalogue.
- Publish generated profiles, snapshots, HTML exports and PokéAPI JSON
  exports through held directory descriptors with an atomic no-overwrite link.
  These outputs now require the supported Linux filesystems and directory
  checks in [new-file publication requirements](#new-file-publication-requirements).

### v1.16.0 — Bounded API Pagination

- AW1520: V1 and V2 workflows support `--depth` and `--max-items`. Step
  announcements identify each request; binding progress reports counts
  without exposing values.
- AW1530: `--paginate` runs up to eight JSON pages from a fixed GET profile
  using a strict `apiweave-pagination-v1` definition. It distinguishes the
  end of the collection from the page limit, rejects repeated cursors, and
  rejects cursor parameter collisions before networking.
- The source distribution includes the deterministic loopback pagination
  demonstration and regression tests.

### v1.15.0 — Dependent API Workflows

- AW1330: add `apiweave-workflow-v2` while keeping V1 workflows compatible.
  V2 `query_from` bindings use JSON Pointer to select values from earlier
  `GET` responses. Supported values are strings up to 1024 UTF-8 bytes and
  signed 64-bit integers. Bindings append URL-encoded parameters without
  replacing existing entries.
- Validate the complete static configuration before networking. Destinations
  stay fixed and must share one normalized origin. Extract and validate
  values at runtime, then check the final encoded request target before
  sending. Workflows stop at the first failure and report completed, failed,
  and unexecuted steps.
- Keep intermediate values in memory only for the steps that need them.
  Responses and query parameters may contain sensitive data. Bind only data
  intended for the destination service, which may log queries.
- AW1410: `--offset` sets the starting species and `--limit` caps how many
  species the PokéAPI demonstration processes sequentially from that page.
  Cache reuse and the default three-stage demonstration remain available.
  `--export-json` keeps its single-species format and rejects `--limit`
  values greater than one before networking.

### v1.14.0

- AW1310: add `--workflow FILE`, a bounded sequential workflow mode
  (`apiweave-workflow-v1`). One invocation runs one to eight ordered `GET` or
  `HEAD` steps; each step references an existing `apiweave-request-v1` profile
  file, so workflows reuse profile validation, request construction, and every
  protection of the single-request modes without a second request format.
  Terminal-safe step identifiers appear verbatim in reports.
- Complete workflow prevalidation happens before the first request: the
  workflow document and every referenced profile are read and validated, and
  every request is fully prepared. Configuration failures exit `2` with no
  network activity, including an invalid later step.
- All steps must target one normalized origin (scheme, hostname, and effective
  port); equivalent IPv6 literal spellings compare as one address, and no DNS
  resolution is performed during validation.
- General HTTP success semantics: a step succeeds on a `2xx` status with
  complete bounded ingestion and applicable response validation. Valid HTML,
  plain text, empty responses, and an explicit JSON `null` are successful
  outcomes; successful responses need not contain JSON.
- Fail-fast execution: steps execute in declared order with exactly one
  request per executed step, and execution stops at the first failure. The
  final `WORKFLOW SUMMARY` line reports completed, failed, and unexecuted
  steps; step outcomes come from structured execution results, never parsed
  terminal output.
- Diagnostic and presentation isolation: HTTP execution is independent of
  terminal streams. Request, inspection, and status diagnostics are
  presentation-only, a failed diagnostic write never changes a structured
  HTTP outcome or its classification, failed announcements abort before any
  network activity, and failed diagnostics end the run with a controlled
  nonzero status. Output-write failures are presentation failures and never
  misclassified as transport or validation outcomes.
- Structured HTTP execution results: direct URL requests, profiles, and
  workflow steps share one execution core that returns a structured outcome
  with retained response metadata, bounded body bytes, and an explicit
  failure classification (`tls`, `timeout`, `transport`, `validation`).
  A known HTTP status survives later transport, timeout, or ingestion
  failures.
- Explicit JSON null handling: an explicit JSON `null` is complete validated
  data with a distinct representation, separate from a response without JSON
  data; the complete validated document is retained independently of display
  selection.
- Snapshot and HTTP security contracts are unchanged: snapshot eligibility,
  `0o600` permissions, and no-overwrite publication; header redaction;
  bounded reads and response limits; TLS verification with optional CA
  bundles; same-origin workflow restrictions.

### v1.13.0

- AW1300: add `--profile FILE`, a reusable local JSON request profile mode
  (`apiweave-request-v1`). One invocation executes exactly one explicitly
  selected request through the existing general-purpose request path, its
  protections and its output controls (`--timeout`, `--max-response-size`,
  `--ca-bundle`, `--header-env`, `--show-body`, `--show-headers`,
  `--headers-only`, `--json-path`, `--depth`, `--max-items`,
  `--save-response`).
- Profile documents are strict UTF-8 JSON limited to 128 KiB, with `url`,
  `method`, `params` (order and repeated names preserved), nonsecret
  `headers`, and native `json` bodies (`POST`/`PUT`/`PATCH` only). A JSON
  body is transmitted with its original source bytes, so numeric spellings
  and internal whitespace survive the wire unchanged. Unknown fields,
  duplicate keys, non-finite numbers, excessive nesting, invalid
  parameters, and incompatible method/body combinations are rejected with
  exit `2` before any network activity.
- Credential values stay runtime-only: `--header-env NAME=ENV_VAR` reads
  them from the environment at execution time; profiles hold no secrets and
  APIWeave claims no comprehensive secret detection.
- New `request_profiles.py` module parses and validates profiles; no second
  request format, HTTP client, or workflow automation runner was added. The
  historical `--p` abbreviation for `--param` is now an explicit alias so
  it survives the new `--profile` prefix.
- The `--save-response` and general-purpose request option diagnostics now
  name `--profile` as a supporting mode.
- `examples/request-pikachu.json` provides a non-sensitive profile example.

### v1.12.0

- AW1210: extend `--save-response` to general-purpose `GET` requests made with
  `--url`. A snapshot is written only for a `2xx` response other than `206`
  with exactly one valid JSON `Content-Type` field and a nonempty body that is
  strictly validated JSON of at most 64 KiB; any JSON
  root type is saved, including `null`. The complete snapshot must fit in
  512 KiB. Saving is opt-in and warns that full response values are persisted.
- Snapshots from `--url` use the reserved operation `url-get` and record no
  request URL, query, headers, environment variable names or credentials as
  metadata. Comparisons involving a `url-get` snapshot warn that request
  targets are not recorded. Historical snapshots and demo snapshot output are
  unchanged.
- With `--url`, `--save-response` rejects other methods, `--header`,
  `--header-env`, `--json-path` and `--headers-only` with exit `2` before any
  network activity, and checks the destination before sending the request.
- Structure and snapshot reports use singular nouns for single entries:
  `array (1 item)`, `object (1 field)`, `1 child not shown`,
  `1 item not shown`.

### v1.11.0

- AW1110: add response output controls for `--url`. `--headers-only` prints
  response metadata and the final-response header block with the established
  redaction, and suppresses body and JSON display. It stays a presentation
  option: the request method, framing, TLS, redirect and size protections are
  unchanged, JSON responses still pass the established JSON validation, and
  invalid combinations exit `2` before any network activity.
- `--json-path`, `--depth` and `--max-items` now also work on live `--url`
  JSON responses, after ingestion and parsing safeguards pass, reusing the
  offline JSON Pointer and structural renderer. `--depth` and `--max-items`
  affect structural JSON rendering only; they do not reject non-JSON HTTP
  responses. `--json-path` requires a JSON response: navigating a non-JSON or
  empty response, or a pointer that does not resolve, fails with a clear
  diagnostic instead of a misleading success. When a pointer is supplied,
  failed JSON validation never falls back to printing the raw body, so
  unselected response content stays hidden.
- Arrays render compactly in the shared structural renderer: at most 10
  entries per array by default, with an exact omission count. Object keys are
  not capped by the item limit. `--max-items N` (1–1000) adjusts the limit
  for live and offline inspection. `--summary` was deliberately omitted:
  `--headers-only`, `--json-path`, `--depth` and compact arrays already solve
  the demonstrated verbosity problem.
- `--depth` and `--max-items` affect structural rendering only and cannot be
  combined with `--show-body`; that combination exits `2` before networking.
- The previously accepted prefixes `--ma`, `--max` and `--max-` keep their
  `--max-response-size` meaning through hidden aliases.
- Structural reports change for live and offline JSON alike: wide arrays no
  longer fill the 256 KiB report with one line per entry. Byte-limit
  truncation still applies to wide objects and long paths.
- `--headers-only` does not reduce the downloaded response-body size and does
  not change the request method.
- Verified with 201 passing regression tests on CPython 3.14.11
  and 201 on CPython 3.12.15.

### v1.10.0

- AW200: add opt-in `--show-headers` for general-purpose `--url` requests. The
  final response's headers display with repeated fields preserved as separate
  lines, in a stable sorted order that implies no security meaning.
- Header names and values render safely: control characters, ANSI escape
  sequences, and line breaks become visible escapes, values cap at 160
  displayed characters (excluding the truncation suffix), and characters the
  output stream cannot encode appear as backslash escapes instead of failing.
- Conservative whole-value redaction for recognized names only: the request
  credential-name policy (including `Set-Cookie`, `X-Access-Token`,
  `X-Auth-Token`, `X-CSRF-Token`), `WWW-Authenticate`, `Proxy-Authenticate`,
  and the URI-valued `Location`, `Content-Location`, and `Link` headers.
  Redaction is not exhaustive secret detection; unrecognized sensitive headers
  can still display escaped.
- Works with `--show-body` and the existing response ingestion, framing, and
  size limits; body-read failures suppress the header block, redirects remain
  unfollowed, and informational 1xx sections are never shown.
- Established CLI behaviour is preserved: default output is unchanged without
  the option, legacy `--sh`, `--sho`, `--show`, and `--show-` abbreviations
  still select `--show-body`, and all option restrictions keep exiting `2`
  before networking.
- Independently verified with 192 passing regression tests on CPython 3.14.11
  and 192 on CPython 3.12.15.

### v1.9.1

- AW191: raise the `--url` response body limit from 64 KiB to 1 MiB by default.
  Add `--max-response-size N` for limits of 1–16 MiB (AWPR02-F01).
- AW191-R1: enforce an independent 1,000,000-unit JSON structural decoding
  budget before parsing, bound field-path and escape rendering without
  oversized temporary strings, and verify bounded response reads with
  regression spies.
- AW191-R2: scan JSON complexity in constant auxiliary space, count escaped
  output exactly, and size deeply nested JSON without recursion. Keep later
  differences visible after unchanged oversized keys.
- Keep HTTP framing, chunk metadata, JSON validation and display, and snapshot
  limits separate from the configurable body limit.

## Python compatibility

- v1.17.0 passed 327 regression tests each on CPython 3.14.11 and CPython
  3.12.15. Python 3.11.5 remains the declared minimum. Neither Python 3.11.5
  nor Python 3.15.3 was runtime-tested for this release.
- v1.16.0 passed 298 regression tests each on CPython 3.14.11 and CPython
  3.12.15 in separate dependency environments. Python 3.11.5 remains the
  declared minimum and was not runtime-tested for this release.
- v1.15.0 declares Python 3.11.5 as the minimum. The release candidate passed
  284 regression tests on CPython 3.14.11 and on CPython 3.12.15 in a separate
  dependency environment. Python 3.11.5 was not runtime-tested.
- AgentVM: v1.14.0 release-candidate verification on CPython 3.14.11 and
  CPython 3.12.15: 269 passing regression tests on each interpreter; Ruff
  lint, Ruff formatting, and `git diff --check` passed, and the AW1310 R4
  loopback verification (local servers only) passed 6/6 on both
  interpreters. The v1.14.0 wheel and source distribution were built from
  the release candidate and verified in fresh isolated installations:
  version, help, `pip check`, loopback workflow and snapshot execution, and
  transmitted request bytes matched the source. Python 3.11.5 remains the
  declared minimum; it was not runtime-verified for this release.
- AgentVM: v1.13.0 release-candidate verification on CPython 3.14.11: 220
  passing regression tests; Ruff lint, Ruff formatting, and `git diff
  --check` passed. The v1.13.0 wheel and source distribution were built from
  the release candidate and verified in a fresh isolated installation:
  version, help, `pip check`, loopback profile execution and transmitted
  request-body bytes matched the source. Independent AW1300 review and its
  R1/R2 corrections, including loopback whitespace regression and
  ambient-environment checks, passed; a final CPython 3.12.15 verification
  of the v1.13.0 candidate remains outstanding.
- AgentVM: v1.12.0 release-candidate verification on CPython 3.14.11 and
  CPython 3.12.15: 208 passing regression tests on each interpreter; Ruff
  lint, Ruff formatting, and `git diff --check` passed. CPython 3.12.15 used
  the existing project dependency directory through `PYTHONPATH`; it was not
  a separately provisioned Python 3.12 environment. The v1.12.0 release wheel
  and source distribution were built from the release commit and verified;
  isolated installation, dependency check, historical snapshot readback and
  loopback snapshot capture/comparison passed. Subsequent learner output
  confirms installed v1.12.0 HTTPS snapshot capture, readback and comparison.
  The permanent pipx dependency-check result and interpreter version for
  v1.12.0 were not independently shown.
- AgentVM: v1.11.0 release-candidate verification on CPython 3.14.11 and
  CPython 3.12.15: 201 passing regression tests on each interpreter; Ruff
  lint, Ruff formatting, and `git diff --check` passed; the offline wheel
  build, temporary isolated installation, installed version and help, offline
  JSON inspection with `--json-path`, `--depth` and `--max-items`, `pip check`
  and checksum verification passed. CPython 3.12.15 used the existing project
  dependency directory through `PYTHONPATH`; it was not a separately
  provisioned Python 3.12 environment. The release was subsequently
  published on GitHub. Permanent Fedora installation remains pending.
- AgentVM: v1.10.0 release-candidate verification on CPython 3.14.11 and
  CPython 3.12.15: 192 passing regression tests on each interpreter; Ruff
  lint, Ruff formatting, and `git diff --check` passed; the offline wheel
  build, temporary isolated installation, installed version and help, offline
  JSON inspection, and installed `--show-headers` verification passed.
  The release was subsequently published on GitHub.
- AgentVM: v1.9.0 development and release-candidate verification completed.
  CPython 3.14.11 passed 164 regression tests; CPython 3.12.15 passed 38 request
  tests. AW190-R1 resolved all four response-framing findings, and the independent
  static corrective review passed. All 160 valid baseline long-option spellings
  and prefixes were preserved. Ruff lint, Ruff formatting, and `git diff --check`
  passed. The offline wheel build, isolated installation, and installed-command
  verification passed. The release was subsequently published on GitHub.
  Permanent Fedora installation remains pending.
- AgentVM: v1.8.1 verified on Fedora 44 with CPython 3.14.11:
  151 passing regression tests, zero failures, errors or skips.
  Ruff lint and format checks, isolated wheel build, wheel source identity,
  temporary installation and installed-command verification passed.
  This presentation-only patch corrects banner alignment and introduces
  the Balanced Catppuccin Mocha semantic colour scheme.
- Fedora desktop: v1.8.1 installed from the verified wheel using pipx
  with CPython 3.15.2. Wheel integrity, dependency checks, version output,
  coloured help and NO_COLOR rendering were verified. The full regression
  suite was not rerun on this desktop runtime. Linux Mint v1.8.1
  installation and verification remain pending.
- AgentVM: v1.8.0 developer verification on Fedora 44 with CPython 3.14.10 and
  Expat 2.9.0: 143 passing regression tests, zero failures or errors, no skips;
  Ruff lint and format checks passed, and direct-script offline comparison was
  verified. The isolated wheel build, temporary installation, and
  installed-command verification completed.
- Linux Mint: v1.8.0 verified on CPython 3.12.3 with Expat 2.6.1, executing
  143 tests: 140 passed, three expected sitemap-related skips, and zero
  failures or errors (`AW180_MINT_RELEASE=PASS`). Verified wheel transfer,
  pipx installation, and installed-module identity verification completed.
  AW140-L01 remains applicable: sitemap inspection requires Expat 2.7.2 or
  newer. Evidence: `APIWeave-v180-Mint-WhSzuC.log`, SHA-256
  `6fc28d74c583ac670180ed608be037d27e880fc6ee824ee06db8aa9b8f2bd5a4`.
- AgentVM: v1.7.0 source verified on Fedora 44 with CPython 3.14.10 and
  Expat 2.9.0: 127 passing regression tests, no skips; Ruff lint and format
  checks passed. Direct-script offline inspection was verified. Installed-command
  and Linux Mint v1.7.0 verification are deferred; earlier Mint evidence and
  AW140-L01 below remain applicable.
- AgentVM: v1.4.0 baseline verified on CPython 3.14.10 with Expat 2.9.0
  and 99 passing tests.
- Linux Mint: v1.2.0 and v1.3.0 verified on CPython 3.12.3. v1.3.0 had 81 passing tests
  (`MINT_V130_VERIFICATION=PASS`). Evidence: `APIWeave-v130-Mint-tUp6EG.log`,
  SHA-256 `c19d3a347d738b532b5fc92e0bd52de80ca0d4613d8eee4926440aa63bcbd13b`.
- Linux Mint: v1.4.0 verified on CPython 3.12.3 with Expat 2.6.1,
  96 passing tests and three expected skips
  (`MINT_V140_VERIFICATION=PASS_WITH_LIMITATION`). AW140-L01: sitemap inspection
  requires Expat 2.7.2 or newer. Evidence: `APIWeave-v140-Mint-5jP9GB.log`,
  SHA-256 `826e4aa0d36597ece2da66c2ffcd02840e5aeff48502af226cf153ae6c4e82ac`.
- AgentVM: v1.5.0 verified on CPython 3.14.10 with Expat 2.9.0 and 105 passing
  tests.
- Linux Mint: v1.5.0 verified on CPython 3.12.3 with Expat 2.6.1, 102 passing
  tests and three expected skips (`MINT_V150_VERIFICATION=PASS_WITH_LIMITATION`).
  AW140-L01 remains applicable; AW150-F01 was closed. Evidence:
  `APIWeave-v150-Mint-7YZAFS.log`, SHA-256
  `0dd74a9d4e820c3a26a3abf75f793ea2391a0c4b94bcd4c60d6714f8905306e1`.
- AgentVM: v1.6.0 verified on CPython 3.14.10 with Expat 2.9.0 and on
  CPython 3.12.15 with Expat 2.8.5; each had 105 passing tests.
- Linux Mint: v1.6.0 verified on CPython 3.12.3 with Expat 2.6.1, 102 passing
  tests and three expected skips (`MINT_V160_VERIFICATION=PASS_WITH_LIMITATION`).
  AW160-F01 is closed; AW140-L01 is retained. Accepted evidence:
  `APIWeave-v160-Mint-JOuz0l.log`, SHA-256
  `778d16c88ab6ef1c6bf820d873240fbecd7df711cb45cad691197ce2a1e8d63e`.
- Current source requires Python 3.11.5 or later for the patched Soup Sieve line.
  The release verification records above describe the versions and dependency
  sets tested at the time. This minimum does not alter older release tags.

## Troubleshooting

- **Cannot create the virtual environment:** Check `python3 --version` and make
  sure your distribution's `venv` support is installed (`python3-venv` on Linux Mint).
- **`No module named 'requests'` or `No module named 'bs4'`:** Activate `.venv`,
  then rerun `python -m pip install -r requirements.txt`.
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

## License

APIWeave is released under the [MIT License](LICENSE).
