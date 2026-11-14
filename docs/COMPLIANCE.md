# Outreach rules

Working guidance for a seller, not legal advice. You are the sender and remain responsible for what goes out; when a market matters to you, have its rules checked once and record the result in `outreach.market_overrides`.

## What the tool does and refuses to do

| Rule | How it is enforced |
|---|---|
| A person reads every message before it is sent | Drafts are stored as `draft`. Only `approved` messages are sent (`outreach.require_approval: true`). Editing a message returns it to `draft` |
| One message per property | A lead gets one draft. A lead or an address that already received a message is skipped at send time |
| Nobody who opted out is written to again | `outreach optout <address>` puts the address on the suppression list, marks the lead `opted_out`, skips its unsent messages, removes its preview page and deploys so the page is offline at once (`--no-deploy` to stage only). The list is checked when drafting and again when sending |
| The sender is identified | Every email ends with a code-generated footer: sender name, company, postal address, why the recipient is being written to and how to opt out. Sending is refused while `sender.company_name`, `sender_name`, `email_from` or `postal_address` is empty |
| No misleading content | The model may only write a subject and a two-sentence opening from supplied listing facts. Its answer is rejected (and the fixed wording used) if it adds numbers, prices, guarantees, superlatives, urgency or fake-reply prefixes such as "Re:" |
| Volume stays small | `outreach.daily_limit` per rolling 24 hours (default 20), one message per recipient domain per day, a random pause between sends, recipient-local business hours only |
| Consent-first countries are not emailed cold | See the market levels below. The lead gets a short message for the property's contact form or listing inbox instead, which you send yourself |
| No dead links | A message is not sent unless its preview page answers at that moment |
| Hard bounces are not retried | A permanent rejection suppresses the address |
| Listing platforms and contact forms are never automated | `outreach assist` opens the page in your own browser profile and puts the text on the clipboard. You sign in, paste and press send. The tool does not type into, fill or submit third-party forms and never sees those credentials |

## Market levels

The model is the one already used in the operator's sales tool (`leads-gen`), extended with the Gulf markets and the Asian holiday markets of the OTAs. Each market also carries its time zone, which decides when the send window is open for a recipient there (Friday and Saturday count as the weekend in the Gulf).

| Level | Meaning | What happens |
|---|---|---|
| `standard` | Cold B2B email is allowed with honest headers and an opt-out | Email draft |
| `caution` | Fine for companies and generic company addresses, not for named individuals or sole traders | Email draft only to generic or role mailboxes (`info@`, `reservations@`, `stay@` ...). A personal address (`first.last@`) is not used |
| `consent` | Prior consent is usually required even between businesses | No email. A contact-form or listing-inbox message is drafted for you to send by hand. When the owner agrees to hear more, record it with `outreach consent <lead> granted` and run `outreach draft <lead>` for the email |

The country comes from the property's address first, then from the top-level domain of the website or mailbox. An unknown country is treated as `caution`. The full table with the note behind each level is `src/staylens/outreach/markets.py`.

To record your own assessment:

```yaml
outreach:
  market_overrides:
    SA: caution
```

## Opt-outs and replies

Replies arrive in your own inbox (`sender.reply_to`). The tool does not read mail, so two commands keep its records true:

```powershell
python -m staylens outreach optout owner@villa.example     # or @villa.example for a whole domain; deploys
python -m staylens outreach mark agoda:123456 replied      # replied | won | lost
```

Handle an opt-out the day it arrives. Every email carries a `List-Unsubscribe` header pointing at the reply address, so a mail client's unsubscribe button produces an ordinary email to you.

## Preview pages and listing photos

A preview shows a property's listing photos, re-edited, to that property's owner. The photos remain theirs (or their photographer's). To keep that use narrow:

- the address is a random token that cannot be guessed, and pages carry `noindex`
- the page stops being served when `outreach.preview_ttl_days` (default 21) have passed. The Worker enforces that date itself, so it holds even if the tool is never run again; the next `publish` deletes the files
- the page offers removal in one click (an email to you); `outreach optout` deletes it and deploys, so it is offline at once
- photos are never published anywhere else by the tool

A purchased tour uses the photos or panoramas the owner supplies or approves.

## Generated surroundings

A 360 sphere made from a photo shows the real photo in the middle and generated surroundings everywhere else (see "360 from photos" in the README). A guest cannot tell where the photo ends, and the generated part may show a door, a window or furniture the property does not have. Hence:

- the tour labels every generated scene: "Areas outside the original photo are AI-generated" (`panorama.disclose`, on by default)
- the owner sees the film and the tour before they are delivered; the spheres are cached, so a correction (a note such as "the bathroom door is behind the camera", a floor plan) costs only the scenes it changes
- the same caution applies to the film, which turns through the generated part; say so when you deliver it
- photos the owner sends for the tour stay theirs, as listing photos do

## Sources

OTA and Google Maps terms restrict automated access. The adapters read public pages only, through your own installed browser, at a human pace, one page at a time; they do not sign in, solve captchas, rotate identities or disguise the browser, and they stop when a site answers with a bot wall. Whether to use a source at all is your decision.
