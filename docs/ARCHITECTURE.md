# Architecture

StayLens is a local-first Python application with two small TypeScript parts: the tour viewer that runs in a visitor's browser and the Cloudflare Worker that serves tours and previews. Everything else runs on the operator's machine, through one command line.

```mermaid
flowchart LR
  subgraph machine["Operator's machine"]
    src["Sources<br/>Agoda · Booking · Airbnb · Google Maps"] --> reg[("Registry<br/>SQLite + files")]
    reg --> enr["Enrichment<br/>own website → contact address"]
    enr --> sco["Scoring<br/>tier A to D"]
    sco --> med["Media<br/>photos → storyboard → teaser film + preview tour"]
    med --> pre["Preview page"]
    pre --> dra["Draft<br/>compliance decision + message"]
    dra --> rev{{"Human review"}}
    rev --> snd["Send (email)<br/>or assisted hand-send"]
    ord["Order form"] --> prov["Provisioner<br/>7 resumable steps"]
    llm[("Claude Code CLI<br/>subscription login")] -.-> med
    llm -.-> dra
  end
  pre --> edge["Cloudflare Worker<br/>static assets"]
  prov --> gh["Private GitHub repository<br/>per tour"]
  prov --> edge
  edge --> owner(["Owner: view.domain/token/"])
  edge --> guest(["Guests: slug.domain"])
```

## Modules

| Package | Role |
|---|---|
| `schemas/` | Pydantic contracts shared by everything: `Listing`, `Contact`, `Storyboard`, `TourConfig` (the order form), `TourManifest` (what the viewer loads), `OutreachMessage` |
| `storage/` | Workspace layout and the SQLite registry: leads, contacts, media, previews, messages, suppressions, tours with their steps, the reasoning cache |
| `fetch/` | Plain HTTP (robots.txt, per-host pacing, circuit breaker), a driven system browser that captures the JSON a page requests, optional SkyScraper backend, bot-wall detection |
| `sources/` | One adapter per site, each emitting normalized `Listing` objects. Parsing is pure functions over captured payloads, covered by recorded fixtures |
| `enrich/` | From a property's own website to the business address a sales enquiry may go to |
| `scoring.py` | Deterministic 0 to 100 score with a reason per part: fit, standard, material, reach |
| `reasoning/` | The agent CLI as a JSON-answering function: strict schema, validation with bounded repair, response cache, budgets, quota handling |
| `video/` | Photo preparation (downloads and files from disk), storyboard (planned, or laid out by the owner's brief), camera-path geometry for photos and for 360 spheres, FFmpeg rendering, QA of the result |
| `panorama/` | 360 spheres from single photos: the photo on a 2:1 canvas, Workers AI completes it, the real photo goes back on top colour-matched; or, with `panorama.generator: local`, `local.py` paints seven perspective views around the photo on this machine's GPU and lays them onto the sphere; `context.py` works out what surrounds each camera, per direction, from all photos, the floor plan and the owner's notes |
| `brief.py` | A property given as photos from disk or by address, with the owner's prompt, photo notes and floor plan (`<lead>/brief.json`) |
| `tour/` | Reprojection of photos onto the sphere, the static site builder (generated-scene labels, the floor plan map), tours drafted from a storyboard and its spheres |
| `previews.py` | The private landing page per lead: film, preview tour, the two offers |
| `outreach/` | Markets and compliance decisions, message composition, mail providers, guarded sending, assisted hand-sending |
| `provision/` | Slugs, the private repository per tour, the edge deploy directory and Cloudflare sign-in, the resumable step runner |
| `pipeline.py`, `cli.py`, `orderform.py`, `report.py`, `doctor.py` | Orchestration and the three operator surfaces: commands, the local order form, `review.html` |
| `viewer/` | Static tour viewer (TypeScript, Vite, Photo Sphere Viewer). Loads `./tour.json`; labels generated scenes; shows the floor plan as a map of the rooms; no third-party requests |
| `edge/` | The Worker: `Host` header to site directory, headers, range requests, the end date of each preview |

## Design decisions

### Read what the page itself requests

OTA and map pages build themselves from JSON APIs. The adapters load a page in the installed Chrome like a visitor and keep the responses the page asks for (`BrowserSession.capture_json`), or the JSON state embedded in the HTML, instead of scraping rendered markup. Markup changes weekly; these payloads change rarely. Each adapter's parsing half is pure functions with trimmed real captures as fixtures, so a site change shows up as one failing parser test next to a recorded example.

The browser is the unmodified system Chrome, one page at a time, paced per host. There is no stealth, fingerprint spoofing, captcha solving or identity rotation. A bot wall raises `BlockedError`, counts against the host's circuit breaker and pauses that host.

### An OTA listing has no owner contact, so the lead is completed elsewhere

Listings show photos, a description and a platform inbox, never an email. Enrichment therefore looks the property up on Google Maps by name and place (a token-based name match that ignores generic words such as "villa" or "resort"), takes the website Google shows, drops booking-channel links, and reads the property's own contact, legal-notice and about pages. Only addresses on the property's own domain or a consumer mailbox are accepted; mailboxes that must not receive a sales message (`privacy@`, `careers@`, `noreply@` ...) are dropped; addresses are never guessed.

### The film: a virtual camera inside a photograph

A listing photo is treated as a rectilinear view with an assumed field of view. FFmpeg's `v360` filter re-renders it through a narrower virtual camera whose yaw, pitch and field of view are animated per frame (`sendcmd`), which gives perspective-correct rotation instead of a flat pan across the picture. `video/lookaround.py` plans each camera path so that all four corners of the view stay inside the photo for every frame, and degrades to a gentle push-in when a photo leaves no room to rotate. This is a look-around inside each photo, not a 360 capture: nothing outside the frame is invented.

The storyboard is the single editorial decision for both products. With the reasoner it orders the shots as a walk (arrival, shared rooms, bedrooms, the pool or view as the closing highlight), drops near-duplicates and unusable pictures, and writes labels and captions; a validator rejects invented facts (prices, awards, superlatives) and the deterministic storyboard is used instead. Shots are rendered once and cached by content, so another aspect ratio or variant reuses them.

### The tour: photos become part of a sphere

The viewer shows spheres. A true 360 panorama (2:1) is used as it is. An ordinary photo is reprojected onto the part of the sphere it covers; the viewer then locks the view to that region, with zoom limits derived from the region and the viewport, so no empty area can be reached at any pan or zoom. The same viewer and the same `tour.json` format serve a guided sequence built from listing photos and a spatial tour built from an owner's panoramas.

### One Worker, static assets, no state

Every tour and preview is a directory of static files. The Worker maps the `Host` header to a directory and adds headers; it reads no database and holds no secret, so there is nothing to back up or patch at the edge. The registry on the operator's machine is the source of truth, and each tour's private repository holds what is needed to rebuild it.

### Provisioning is a list of idempotent steps

`validate → media → build → repo → deploy → verify → notify`, with per-step state in the registry. A retryable failure is retried with backoff and then leaves the tour `failed`; running it again resumes at the failed step. Safety checks run before anything changes: the slug, the account that owns the zone (the Worker is deployed there and nowhere else), and DNS records that a deploy would replace.

### The reasoner is a function, and optional

`ReasoningEngine.call(task, system, prompt, Model)` returns a validated Pydantic object. The backend is the Claude Code CLI the operator is signed in to (`claude -p --json-schema`, no tools, safe mode; images are passed as files in an otherwise empty directory with only the `Read` tool). API-key variables are stripped from the child environment, so a run never switches to pay-as-you-go silently. Answers are cached by a hash of everything that defines the question; budgets cap calls per run; a usage-limit error stops the run and the next run continues from the cache. Without a CLI every task has a deterministic implementation.

The model writes two things only: the storyboard and the subject plus two-sentence opening of an email. Identity, offers, prices, the opt-out footer, compliance decisions and scoring are code.

### Outreach is designed around a person

Drafts wait for review. Every rule is checked when drafting and again when sending: suppression list, one message per property and per address, the market's level, daily and per-domain caps, the recipient's local business hours, a preview that actually answers. Channels that belong to a third party (a listing platform's inbox, a website contact form) are never automated: the tool opens the page, puts the text on the clipboard and waits for the operator.

## Data

The workspace (`paths.workspace`, default `./workspace`, git-ignored):

```text
staylens.db                  registry
raw/<source>/                captured payloads (debugging; fixtures are trimmed from these)
leads/<lead>/photos/         downloaded photos and photos.json
leads/<lead>/video/          storyboard.json, shot cache, films, posters
leads/<lead>/tour/           preview tour site
previews/<token>/            preview landing pages as built
tours/<slug>/                purchased tours: media, built site, repository snapshot
edge/                        Worker deploy directory; sites/ is what gets served
outbox/                      .eml files written by the log mailer
reports/review.html          the review page
```

Lead stages: `new → detailed → contactable | no_contact → media_ready → published → drafted → contacted → replied → won | lost`, or `opted_out` at any point. Steps only ever move a lead forward.

## Testing

| Suite | Command | Covers |
|---|---|---|
| Python | `python -m pytest` | Parsers on recorded captures, contact extraction, compliance and send guards, composition rules, provisioning with fakes and real git against local repositories, camera geometry, small real renders and site builds (`media` marker) |
| Viewer | `npm test` in `viewer/` | View-limit and zoom-limit geometry, manifest validation, page states |
| Edge | `npm test` in `edge/` | Routing by host, traversal attempts, headers, range requests |

Tests need no network. Live checks against real sites are run by hand; the `live` marker is excluded by default.
