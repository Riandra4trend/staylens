# Hosting and rollout

One Cloudflare Worker with static assets serves everything:

| Address | Content | Directory in `workspace/edge/sites/` |
|---|---|---|
| `https://<slug>.<base_domain>/` | a purchased tour | `<slug>/` |
| `https://<previews_label>.<base_domain>/<token>/` | a private preview page (film, preview tour, offers) | `_p/<token>/` |

The Worker (`edge/src`) maps the `Host` header to a directory, sets cache and security headers, answers range requests for the films and returns 404 for anything else. It holds no secrets and no state.

A preview is served only while the list written at every deploy (`src/previews.json`: each token with the end of its life, taken from the registry) names it with a date in the future. A preview page therefore disappears on the date it announces without another deploy, and a directory the registry does not know is never served.

Every response carries `Cache-Control: no-transform`, so Cloudflare serves the files exactly as built. Zone features that rewrite HTML (the Web Analytics beacon, Rocket Loader, email obfuscation) therefore do not apply to tours and previews, and Web Analytics shows no visits for them. Request counts are under Workers & Pages > `<worker_name>` > Metrics.

**Deploy from one workspace only.** Every deploy replaces the Worker's whole file set with `workspace/edge/sites`. A deploy from a second machine or a second workspace would take the tours and previews of the first one offline. Keep `workspace/` (at least `staylens.db` and `edge/`) backed up. Each tour's repository holds its order form (`tour.json`) and source images, the two inputs `tours order --config-file` takes.

## From order to live address

`tours order` (or the form at `tours form`) stores the order and runs seven steps. Each step is idempotent and its state is kept in the registry, so a failed order resumes where it stopped: `python -m staylens tours provision <slug>`.

| Step | Work |
|---|---|
| `validate` | Slug shape, reserved words, not used by another tour; every image exists |
| `media` | Copies (or downloads) every scene image and the logo into `workspace/tours/<slug>/media`, so the order is self-contained |
| `build` | Builds the static site into `workspace/tours/<slug>/site` |
| `repo` | Creates the private repository `<owner>/<repo_prefix><slug>` and pushes one commit: `tour.json`, `media/`, `README.md` |
| `deploy` | Puts the site into `sites/<slug>/`, writes `wrangler.jsonc` and runs `wrangler deploy` |
| `verify` | Polls `https://<slug>.<base_domain>/tour.json` until it serves this tour's id (a new certificate can take a few minutes). The host is resolved through public DNS, not the local resolver: see below |
| `notify` | Emails the owner the live address, when the order names an owner |

A retryable failure (network, Cloudflare, GitHub) is retried after 30 seconds, 2 minutes and 8 minutes; then the tour is `failed`. A configuration error fails at once. `tours status <slug>` shows every step.

**A new address and your own network.** The first lookup of a new host happens before Cloudflare has created its record, and DNS resolvers cache that "does not exist": Cloudflare zones ask for 30 minutes (the SOA minimum), and some router and ISP resolvers keep it longer. `verify` and the preview checks therefore ask public DNS (Cloudflare's DNS over HTTPS) and connect to the address it gives, with the certificate checked for the host name. Your own browser still goes through your network's resolver and may show "site can't be reached" for a while after a tour goes live, although every other network already reaches it. To look right away, turn on Chrome's secure DNS (Settings > Privacy and security > Security > Use secure DNS > Cloudflare) or use a phone on mobile data. `ipconfig /flushdns` clears only the Windows cache.

## Repositories

- One private repository per tour, named `<repo_prefix><slug>` (default `staylens-tour-<slug>`), in the account `gh` is signed in to. An organization is refused unless `github.allow_organization` is set.
- The repository is the tour's source of truth: the order form as `tour.json` (without the owner's contact details) plus the source images. The site can be rebuilt from it alone.
- An existing repository is adopted only when its `tour.json` carries the same tour id. A repository of that name that belongs to something else is never touched.
- Commits are authored as `github.author_name` / `github.author_email` (default: your login and GitHub no-reply address). Messages are plain descriptions of the change, with no tool attribution or co-author trailers.

## Sign-in

```powershell
python -m staylens edge login    # opens Cloudflare in the browser: choose the account that owns the zone
gh auth status
python -m staylens doctor
```

`wrangler login` normally keeps one login for the whole machine, shared by every project. A machine that deploys for more than one Cloudflare account would then send a deploy to whichever account was used last. StayLens therefore keeps a sign-in of its own per base domain (`hosting.login: project`, stored under `%LOCALAPPDATA%\staylens\cloudflare\<base_domain>`), and the machine-wide login of your other projects is never read or changed. Cloudflare variables in your shell (`CLOUDFLARE_API_TOKEN` and the like) are not passed on to deploys either.

| `hosting.login` | Deploys use |
|---|---|
| `project` (default) | the sign-in made with `python -m staylens edge login` |
| `global` | the machine-wide `npx wrangler login` |
| either, with `STAYLENS_CLOUDFLARE_API_TOKEN` set | that API token (template "Edit Cloudflare Workers" plus Zone > Zone > Read, limited to the zone's account). For machines without a browser |

Before every deploy the sign-in is asked which account holds the zone of `hosting.base_domain`, and the Worker is deployed to that account. A sign-in that cannot see the zone is refused before anything is uploaded, so a wrong login never leaves a Worker behind in another account. `doctor` shows the zone and account a deploy would use; `hosting.account_id` optionally pins the account.

The browser sign-in grants wrangler its standard set of permissions on that account (Workers, routes, D1, Pages and more). For a narrower grant use an API token limited to Workers and Zone Read.

## Mode 1: `custom_domain` (default)

Every tour host and the previews host is attached to the Worker as a Custom Domain. Cloudflare creates the DNS record and the certificate. Nothing else in the zone is affected, so this is the mode for a domain that also runs other things.

- Works with the wrangler login alone; no API token and no dashboard step
- Going live changes the zone: one DNS record and one certificate per tour
- Safety check before each deploy: a host that already resolves in DNS and was not attached by this workspace is refused, because wrangler would replace the existing record. This applies to the previews host on the first deploy as well (pick another `hosting.previews_label` if `view` is taken)
- A zone that has a wildcard DNS record makes every name resolve, so every new host is refused: use wildcard mode there

## Mode 2: `wildcard`

One route `*.<base_domain>/*` sends every sub-domain to the Worker. Going live changes nothing at Cloudflare; a new tour is online as soon as the Worker is deployed.

One-time setup in the Cloudflare dashboard (the wrangler login cannot edit DNS):

1. DNS > Records > Add record: type `AAAA`, name `*`, content `100::`, proxied
2. Set `hosting.mode: wildcard` and deploy

The Worker then runs in front of **every** sub-domain of the zone. Hosts that are not tours are passed through to whatever served them before (`hosting.passthrough_unknown_hosts`), but each such request still counts as a Worker request and depends on this Worker. Use this mode on a domain that exists for tours; on a shared company domain use `custom_domain`.

## Limits to plan for

| Limit | Value | Effect |
|---|---|---|
| Static asset files per Worker version | 20,000 on the Free plan; `hosting.max_files` stops at 18,000 | A tour is about 15 files plus two per scene; a preview with its tour about 40 |
| Size of one asset | 25 MiB | A 20 second teaser is about 10 MB (`video.teaser_crf`); a larger file is refused when the site is staged |
| Worker requests | 100,000 a day on the Free plan, shared by every Worker in the account | Every file request runs the Worker. One tour view is roughly 20 to 40 requests, so about 3,000 views a day if the account serves nothing else. Workers Paid ($5 a month) includes 10 million requests |
| Worker CPU | 10 ms per request on the Free plan | Seeking in a film makes the Worker read the whole file to cut the requested range out. If films stall under load, raise `video.teaser_crf` (smaller files) or move to Workers Paid |
| Custom Domains | one per tour in `custom_domain` mode | No practical limit at this scale |

## Day-to-day commands

```powershell
python -m staylens edge status                 # what is staged and where it is served
python -m staylens edge deploy                 # deploy staged previews and tours
python -m staylens tours list
python -m staylens tours status <slug>
python -m staylens tours provision <slug>      # resume a failed order
python -m staylens tours order ... --replace   # rebuild a live tour in place from a new order
python -m staylens tours offline <slug>        # take a tour off the web, keep it (provision brings it back)
python -m staylens tours remove <slug>         # take a tour off the web and forget it (repository is kept)
```

To test the Worker locally without deploying:

```powershell
cd workspace\edge
npx wrangler dev -c wrangler.dev.jsonc
curl.exe -H "Host: <slug>.<base_domain>" http://127.0.0.1:8787/tour.json
```

## Rollback

`npx wrangler rollback` in `workspace\edge` returns all traffic to the previous Worker version, including the previous set of files. Then fix the cause and deploy again.

After `tours remove` or `tours offline`, the next deploy no longer lists the tour's host. In `custom_domain` mode wrangler then detaches its Custom Domain and deletes the DNS record, so the name stops resolving (observed on weaveward.com); in `wildcard` mode the name keeps resolving and the Worker answers 404.

`tours offline <slug>` keeps the tour: its order, build and repository stay, and `tours provision <slug>` puts the same version back (the host is attached again). `tours remove` forgets the tour, but its repository is kept and stays bound to the removed tour's id, so a new tour under the same slug is refused at the `repo` step until the repository is renamed or deleted. To update a tour, do not remove it: order it again with `--replace` (`tours order --lead <lead> --slug <slug> --replace`). The order is rebuilt in place under the same id, address and repository, the current version stays online until the new one is deployed, and the owner is not emailed again.
