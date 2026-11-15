# StayLens

**Finds luxury villas and apartments, turns their listing photos into a look-around film and a walkable virtual tour, and helps you offer both to the owner.** When an owner buys a tour, one form puts it online at its own sub-domain with a private repository behind it.

![Python](https://img.shields.io/badge/python-3.12--3.14-3776AB)
![Platform](https://img.shields.io/badge/platform-Windows%2011%20x64-0078D6)
![mypy](https://img.shields.io/badge/mypy-strict-2A6DB2)
![ruff](https://img.shields.io/badge/lint-ruff-D7FF64)

Everything runs on your own machine: scraping through your installed Chrome, rendering with FFmpeg, and the editorial calls through the Claude Code CLI you are already signed in to (or no model at all). Only the finished previews and tours are published, to a Cloudflare Worker on your domain.

## What you sell

| Product | What the owner gets | Default price |
|---|---|---|
| **Overview film** | A 30 to 45 second film in landscape and portrait. Each photo becomes a full 360 sphere and the camera turns through it, so it feels like standing in the room and looking around. The preview page shows a short marked teaser; `film` renders the finished one | $200 |
| **Virtual tour** | A walk-through at `https://<name>.<your domain>`: guests move from room to room, look all around each room, read info markers, find their way on the floor plan and book from inside the tour. Works from ordinary photos (made into 360 spheres) and from real 360 panoramas | $300 |

Prices, names and descriptions are settings (`offers`).

## How it works

```mermaid
flowchart LR
  d["discover<br/>Agoda · Booking · Airbnb<br/>Google Maps"] --> e["enrich<br/>own website<br/>contact address"]
  e --> m["media<br/>teaser film<br/>preview tour"]
  m --> p["publish<br/>private preview page"]
  p --> o["outreach draft<br/>compliance decision"]
  o --> r{{"you review"}}
  r --> s["send email<br/>or hand-send"]
  s --> b(["owner buys"])
  b --> t["tours order<br/>repository + live site"]
```

| Step | Command | What happens |
|---|---|---|
| Discover | `discover agoda -l "Seminyak, Bali" -t villa` | Listings with name, type, place, price, rating and photos become leads, scored A to D |
| Enrich | `enrich` | Reads the detail page, finds the property's **own** website (through Google Maps when the source is an OTA) and the business address published there |
| Media | `media` | Downloads the photos, plans a storyboard, renders the watermarked teaser in 16:9 and 9:16, builds a short preview tour (from 360 spheres when `panorama.previews` is on) |
| Publish | `publish` | Puts a private page online at `view.<domain>/<token>/`: film, tour, the two offers. Unguessable address, `noindex`, expires after 21 days |
| Draft | `outreach draft` | Writes one message per property with the preview link. Chooses email only where the market's rules allow it; otherwise a short text for the contact form or listing inbox |
| Review | `report`, `outreach approve 12` | You read every message. Nothing is sent without approval |
| Send | `outreach send`, `outreach assist` | Emails go out within daily caps and the recipient's business hours. Contact forms and listing inboxes are opened for you with the text on the clipboard; you press send |
| Deliver | `film agoda:281425`, `tours order --lead agoda:281425 --slug villa-kayu-raja` | The finished film, or the tour: private repository, build, deploy and a check that `https://villa-kayu-raja.<domain>/` answers. Both are made from 360 spheres |

`run` chains discover to draft for one location and stops before anything is sent.

## 360 from photos

A listing photo shows about a quarter of a room. For the delivered film and tour each photo becomes a full 360 x 180 degree sphere:

1. The photo is placed on a 2:1 equirectangular canvas where a camera with its field of view would see it; everything else is left blank.
2. An image model fills in the rest of the room or garden, told what the space is (indoors or out), what lies around the camera and what the property is like. The reasoning model writes that from all the photos and the floor plan; your notes in the brief come first.
3. The real photo is put back on top at full resolution, the generated part colour-matched to it and blended at the edge. Only the photo area is real.

The tour labels every generated scene ("Areas outside the original photo are AI-generated"); `panorama.disclose: false` removes the label, which you should only do for spheres the owner has approved. The film turns the camera through the sphere (`video.pano_sweep_deg`, default 100 degrees) instead of panning inside the photo.

Two generators can make the spheres (`panorama.generator`):

| | `workers_ai` (default) | `local` |
|---|---|---|
| Where | Workers AI (FLUX.2 [dev]) in the Cloudflare account that owns your domain, through the same sign-in as deploys | This machine's NVIDIA GPU, 6 GB or more: SDXL inpainting |
| Cost | About 7,000 Neurons, USD 0.08, per 1920 x 960 sphere | Electricity |
| Time per sphere | Under a minute | About 9 minutes on an RTX 2060 6 GB (seven views of 50 to 90 seconds) |
| Result | One coherent sphere | Softer; seven views that can disagree slightly where they meet |
| Setup | None | `uv sync --extra local-gpu` (PyTorch with CUDA 12.6 and diffusers, about 3 GB); the first sphere downloads the model, 6.8 GB |

Workers AI: a 10-scene tour is about USD 0.80, made once and cached. The free 10,000 Neurons a day are not enough in practice: they cover one sphere, and after a day of tests that went over them the account was still refused the next day although it had used nothing since. Plan on the Workers Paid plan (USD 5 a month, then USD 0.011 per 1,000 Neurons). Preview pages stay on the plain photos unless `panorama.previews` is on (about USD 0.40 per preview).

Local: a model that fits a laptop GPU cannot paint an equirectangular sphere in one go, but it paints ordinary photos well. So the camera turns to seven overlapping directions (front, right, left, two behind, floor, ceiling) and the model paints what is still unknown in each, seeing what is already there, starting from the nearest known colours (sky above, grass below) rather than grey, which made it frame the photo like a window in a room; every view is laid back onto the sphere. The reasoning model describes each direction separately, so the view to the right gets what is to the right and the room's bed is painted once. Its weights are kept in 8-bit floats on the GPU (3 GB at peak): in half precision they overflow 6 GB, the driver spills into system memory and a view takes eight minutes. The model runs in a process of its own, started for each sphere (half a minute) and ended after it; when the card runs out of memory (other programs use it too) that process is replaced and the view painted again, up to three times. `doctor` checks the packages, the GPU and the downloaded weights. A 10-scene tour is about an hour and a half; spheres are cached like the others.

Generated surroundings are a plausible continuation, not a record: a wardrobe or a door may sit where the real room has none. Notes such as "glass door to the pool behind the camera", other photos of the same room and a floor plan make them closer to the truth; the owner should see the spheres before they go live.

## Adding a property

```powershell
# By its Airbnb address (Agoda and Booking: use discover)
& $py -m staylens add "https://www.airbnb.co.id/rooms/48024346"

# As photos from disk, with what the photos cannot show
& $py -m staylens add --photos C:\foto\serenity --name "Serenity Villa" --location "Dago, Bandung" `
    --prompt "Modern two-storey villa among pine trees" --layout C:\foto\denah.jpg `
    --note "kamar.jpg=Ensuite bathroom door behind the camera, wardrobe on the left"

# Everything in one file (see src/staylens/brief.py for the format)
& $py -m staylens add --brief C:\foto\serenity\brief.yaml

& $py -m staylens leads photos manual:serenity-villa   # photo numbers for --note NUMBER=...
```

A brief can list the photos one by one with a room name, a caption for the film, a note on what is around the camera, indoors or out and the camera's spot on the floor plan; the film and the tour then follow that order. The floor plan is shown in the tour as a map with a marker per room. For a listing address, notes refer to photo numbers (`leads photos`).

Then make what was sold: `film <lead>` for the film only, `tours order --lead <lead> --slug <name>` for the tour, or both. Run `film` first when both were sold: the tour reuses its spheres. To bring a live tour up to date (new photos, 360 spheres) order it again with `--replace`: same address and repository, and the current version stays online until the new one is deployed. Do not remove a tour to rebuild it: its repository still belongs to the removed tour, so a new order under the same slug is refused.

## Measured run

`run agoda -l "Seminyak, Bali" -t villa -n 20 --enrich 4 --media 1` on a Ryzen 9 4900H laptop, 14 November 2026, default settings. Wall time 212 seconds:

| Step | Result |
|---|---|
| Discover | 20 villas from one search page (the site reported 2,686 matches), each with price, rating, coordinates and 10 photos |
| Enrich (best 4) | Detail pages read (100+ photos each), own website found through Google Maps for all 4, business address found for all 4 |
| Media (best 1) | 16 photos downloaded; teaser 16:9 and 9:16, 21 seconds each, about 55 seconds of rendering per film at 1080p; preview tour with 6 scenes |
| Draft | One email draft to the villa's `info@` address with the preview link, waiting for review |

Each adapter was also run on its own against the live site that day:

| Source | Query | Result |
|---|---|---|
| Agoda | villas in Seminyak, limit 60 | 60 listings in 39 s; 143 and 119 photos on two detail pages |
| Booking.com | villas in Mykonos, limit 40 | 40 listings in 42 s; 88 and 72 captioned photos on two detail pages |
| Airbnb | villas on Palm Jumeirah, limit 30 | 30 listings in 8 s; 47 and 40 photos with room names |
| Google Maps | "luxury villa rental", Palm Jumeirah, limit 30 | 30 places in 12 s, 24 with a website, 14 with a phone |
| Contact finder | 10 villa and riad websites | A usable business address on 8; one site had none and one answered with a captcha wall |

Sites change. When an adapter stops finding what it reads it raises an error naming the missing part, and its parser tests show which recorded payload no longer matches.

## Install

Windows 11 x64 is the tested platform.

1. **Python 3.12 to 3.14** from python.org and [uv](https://docs.astral.sh/uv/). Create the environment from the python.org interpreter (Smart App Control blocks uv-managed Python launchers):

   ```powershell
   uv venv --python "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe" .venv
   uv sync
   ```

2. **FFmpeg 7 or newer**: `winget install Gyan.FFmpeg.Essentials`
3. **Google Chrome** (the scrapers drive the installed browser; nothing is downloaded)
4. **Node.js 22.12 or newer** (builds the tour viewer and deploys the Worker)
5. **GitHub CLI** signed in to your personal account: `gh auth login`
6. **Claude Code** signed in (optional): `claude login`. Without it the deterministic templates are used
7. **NVIDIA GPU with 6 GB or more** (optional, for `panorama.generator: local`): `uv sync --extra local-gpu`

Then:

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m staylens init          # writes staylens.yaml; fill in sender and hosting
& $py -m staylens edge login    # Cloudflare account that owns your domain
& $py -m staylens doctor        # checks every tool, sign-in and setting
```

Always start it as `python -m staylens` (console-script `.exe` shims are blocked by Smart App Control).

## Quick start

```powershell
# 1. Find leads
& $py -m staylens discover agoda -l "Seminyak, Bali" -t villa -n 40
& $py -m staylens discover maps --region uae -k "luxury villa rental" -n 30
& $py -m staylens add "https://www.airbnb.com/rooms/48024346"   # one listing by its address
& $py -m staylens leads list --tier B

# 2. Complete them and build the pitch
& $py -m staylens enrich -n 10
& $py -m staylens media -n 3
& $py -m staylens publish
& $py -m staylens outreach draft

# 3. Review, then send
& $py -m staylens report                    # workspace\reports\review.html
& $py -m staylens outreach approve 1 2
& $py -m staylens outreach send
& $py -m staylens outreach assist           # contact forms and listing inboxes, by hand

# 4. An owner bought the film or the tour
& $py -m staylens film agoda:281425 --title "Villa Kayu Raja"   # workspace\leads\agoda-281425\video\full_*.mp4
& $py -m staylens tours order --lead agoda:281425 --slug villa-kayu-raja --title "Villa Kayu Raja" `
    --owner-name "Made" --owner-email made@villakayuraja.example
& $py -m staylens tours form                # or fill in the form at http://127.0.0.1:8765
```

Region presets for `--region`: `uae`, `saudi` (alias `arab`), `gulf`, `uk`, `us`, `europe`. Each is a list of destinations in `src/staylens/regions.py`; `-l` takes any place.

## Sources

| Source | Reads | Gives |
|---|---|---|
| `agoda` | The search and property APIs the pages request | Villas by area with price, stars, guest score, coordinates; 100+ gallery photos, description, amenities |
| `booking` | The JSON state embedded in search and property pages | The same, with captioned photos |
| `airbnb` | The embedded search and listing state | Listings, the host's photo tour with room names, amenities, host first name |
| `maps` | Google Maps search results and place panels | Businesses with their **website and phone**, the entry point for regions without OTA coverage. Also used to find the website of an OTA listing |

Listings on OTAs never show an owner's email. `enrich` finds the property's own site and reads its contact, legal-notice and about pages; where there is none, the lead gets a message for the listing's inbox instead.

The adapters behave like a visitor: public pages, your own browser, one page at a time at a human pace. They do not sign in, solve captchas or disguise the browser, and they stop when a site answers with a bot wall. An optional [SkyScraper](https://github.com/maulanasdqn/skyscraper) deployment can render property websites that refuse plain requests (`fetch.skyscraper`).

## The model's part

| Task | With Claude Code | Without |
|---|---|---|
| Storyboard | Looks at a contact sheet of the photos, orders them as a walk, drops duplicates and unusable pictures, writes labels and captions | Room-priority order from captions, neutral labels |
| Email opening | Subject and two sentences grounded in the listing's facts | Fixed wording |

The CLI runs as `claude -p --json-schema` with your subscription login. API-key variables are removed from its environment, so a run never becomes pay-as-you-go by accident. Every answer is validated (no invented prices, awards or superlatives; no fake "Re:" subjects) and cached; `reasoning.max_calls_per_run` caps a run; when a usage limit is hit the run stops and continues from the cache next time. Scoring, prices, the opt-out footer and all compliance decisions are code, never the model.

## Outreach rules

- A person approves every message. One message per property, never a second one to an address that was already written to
- Each email carries your name, company, postal address and how to opt out; sending is refused while any of these is missing from `sender`
- Countries where cold B2B email needs prior consent are not emailed; the lead gets a contact-form message that you send by hand. `outreach consent <lead> granted` records an opt-in
- `outreach optout <address>` suppresses an address for good and takes its preview page offline in the same run
- Default caps: 20 emails per 24 hours, one per recipient domain per day, the recipient's local business hours only

Details, the market table and how to record your own legal assessment: [docs/COMPLIANCE.md](docs/COMPLIANCE.md).

## Hosting and rollout

One Cloudflare Worker with static assets serves every preview and tour. A purchased tour goes through seven resumable steps (`validate`, `media`, `build`, `repo`, `deploy`, `verify`, `notify`) and ends with:

- `https://<slug>.<base_domain>/`, live and verified
- the private repository `<you>/staylens-tour-<slug>` holding the order form and the source images, enough to rebuild the site

Two hostname modes: `custom_domain` attaches each tour host separately and leaves the rest of your zone alone; `wildcard` routes `*.<base_domain>` to the Worker so going live changes nothing at Cloudflare. StayLens keeps its own Cloudflare sign-in per domain and deploys only to the account that owns the zone. Setup, limits and rollback: [docs/HOSTING.md](docs/HOSTING.md).

Try it with the bundled sample (six CC0 panoramas from Poly Haven):

```powershell
& $py -m staylens tours order --config-file examples\demo-villa.yaml
```

## Configuration

`staylens.yaml` (git-ignored) holds the settings; [staylens.example.yaml](staylens.example.yaml) lists the ones you are likely to change and `src/staylens/config.py` all of them. `--set key.path=value` overrides any setting for one command. Secrets never go into the file: each provider names an environment variable, which a git-ignored `.env` next to the config can supply ([.env.example](.env.example)).

| Section | Controls |
|---|---|
| `sender` | Who the outreach comes from. Required before anything is drafted or sent |
| `offers` | Names, descriptions and prices of the two products |
| `outreach` | Approval, caps, send window, preview lifetime, market overrides |
| `mail` | `log` (writes `.eml` files, sends nothing; the default), `resend`, `cloudflare` or `smtp` |
| `hosting` | Base domain, previews label, hostname mode, Cloudflare sign-in |
| `github` | Owner and name prefix of the tour repositories |
| `reasoning` | Backend, model, vision, budgets |
| `video`, `tour` | Aspect ratios, shot counts, watermark, music, image sizes |
| `fetch` | Pacing, robots.txt, browser channel, SkyScraper |

## Commands

| Command | Purpose |
|---|---|
| `init`, `doctor [--probe]` | Write the config; check tools, sign-ins and settings |
| `discover SOURCE` | Find leads (`-l` location or `-r` region, `-t` type, `-k` keywords, `-n` limit, `--min-price`, `--min-stars`) |
| `add URL`, `add --photos PATH --name NAME`, `add --brief FILE` | A property by its Airbnb address or as photos from disk, with optional `--prompt`, `--note`, `--layout` (floor plan) (Agoda and Booking addresses carry no property id: use `discover`) |
| `leads list`, `leads show ID`, `leads photos ID` | Leads best first; everything known about one; its photos with their numbers and a contact sheet |
| `enrich`, `media`, `publish` | The three steps between a lead and a pitch; each takes lead ids or picks the best ready ones |
| `film ID [--title NAME]` | The finished film for a sale, landscape and portrait, without the preview mark: `workspace\leads\<lead>\video\full_*.mp4`, for you to send to the owner |
| `outreach draft / list / show / edit / approve / reject` | Write and review messages |
| `outreach send`, `outreach assist` | Send approved emails; hand-send the other channels |
| `outreach consent / optout / mark` | Record an opt-in, an opt-out, a reply or a sale |
| `suppress add / remove / list` | The do-not-contact list |
| `tours order / form / provision / status / list / remove` | Sell, deliver and manage tours (`tours order --lead ID --slug S --title NAME`: the name the owner uses instead of the listing's title) |
| `edge login / deploy / status` | The Cloudflare Worker |
| `report` | `workspace\reports\review.html`: leads, films, drafts and the commands to act on them |
| `run SOURCE -l PLACE` | Discover to draft in one go |

## Development

```powershell
& $py -m pytest                 # 1,700+ tests, no network; includes small real renders
& $py -m ruff check src tests
& $py -m mypy
npm test --prefix viewer        # tour viewer
npm test --prefix edge          # Worker
```

```text
src/staylens/
├── sources/ enrich/ scoring.py     leads
├── video/ tour/ previews.py        the two products and the pitch page
├── outreach/                       compliance, composition, sending
├── provision/                      repository, deploy, step runner
├── reasoning/ fetch/ storage/      model calls, fetching, registry
└── cli.py pipeline.py orderform.py report.py doctor.py
viewer/                             tour viewer (TypeScript, Photo Sphere Viewer)
edge/                               Cloudflare Worker
docs/                               ARCHITECTURE, HOSTING, COMPLIANCE
```

Design and decisions: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Responsible use

- **Site terms.** OTAs and Google Maps restrict automated access in their terms. The adapters keep to public pages at a visitor's pace, but whether to use a source is your decision and your account's risk
- **Photos.** Listing photos belong to the owner or their photographer. Previews show them only to that owner, on an unlisted page that expires and is removed on request. Use only material the owner supplies or approves in a delivered film or tour
- **Email.** You are the sender. Keep volumes small, send from a domain with SPF, DKIM and DMARC, honour opt-outs the day they arrive, and have the rules of the countries you write to checked. The built-in market levels are working guidance, not legal advice
- **FFmpeg.** The Windows "essentials" build is GPL; using it as an external program is fine, redistributing it carries GPL obligations
