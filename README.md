<p align="center">
  <img src="docs/assets/bot-avatar.png" width="96" height="96" alt="Flat Hunt bot avatar: a house under a magnifying glass">
</p>

<h1 align="center">flat-hunt</h1>

<p align="center">A rental-listing collector for Lviv. Every 10 minutes it pulls new flats from three sites, reads each description with Gemini to find the address, fees and restrictions, works out the real cost and the walking time, flags likely scams and sends only the worthwhile ones to Telegram.</p>

<p align="center">
  <a href="https://github.com/spiowm/flat-hunt/actions/workflows/ci.yml"><img src="https://github.com/spiowm/flat-hunt/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

<p align="center"><a href="#demo">Demo</a> · <a href="#results">Results</a> · <a href="#how-it-works">How it works</a> · <a href="#llm-step">LLM step</a> · <a href="#engineering-notes">Engineering notes</a> · <a href="#setup">Setup</a></p>

## Demo

Each listing arrives as one card: price and price per person, walking minutes to the reference point, who is renting it out, which rooms the photos show, how long it has been listed, the seller's account age, and a 0–100 score. Facts that exist only in the free-text description (utilities, agency fee, required repairs) are pulled out by Gemini. The keyboard buttons return the current top for one-, two- or three-room flats. The bot speaks Ukrainian.

<table>
  <tr>
    <th>New listings</th>
    <th>Scam and LLM flags</th>
    <th>Top on request</th>
  </tr>
  <tr>
    <td valign="top"><img src="docs/assets/demo-cards.webp" height="500" alt="Two listing cards: a two-room flat 19 minutes away scored 78, and an owner's one-room flat with no agency fee scored 86, with notes extracted from the description"></td>
    <td valign="top"><img src="docs/assets/demo-risk.webp" height="500" alt="A card flagged as medium risk because the price is 40 percent below the market, and a three-room flat with the full agency fee"></td>
    <td valign="top"><img src="docs/assets/demo-top.webp" height="500" alt="After the 2-room button the bot lists the current top eight two-room flats with price, area, walking minutes and score"></td>
  </tr>
</table>

Cards from a run on 22 November 2026. Agency phone numbers are blurred.

## Results

The collector ran on a VPS from 16 to 30 August 2026 while I was looking for a flat, and the flat I rented came from one of its cards.

| | Count |
| --- | --- |
| Listings collected from OLX, LUN and DIM.RIA | 1908 |
| Passed the hard filters (price band, distance, restrictions, fresh seller accounts) | 673 |
| Sent to Telegram after scoring and deduplication | 371 |

## How it works

```mermaid
flowchart LR
    OLX[OLX<br/>prerendered page state] --> N[Normalise]
    LUN[LUN<br/>Next.js stream payload] --> N
    RIA[DIM.RIA API<br/>request budget] --> N
    N --> RX[Street from text<br/>regex]
    N --> LLM[[Gemini<br/>JSON schema, once per listing]]
    RX --> G[Geocode, walking time<br/>Nominatim, OSRM]
    LLM -->|street and house<br/>when the regex fails| G
    LLM -->|agency fee, utilities, deposit,<br/>pets, backup power, layout,<br/>red flags| F{Hard filters}
    G --> F
    F --> S[Score 0–100<br/>real cost, scam flags]
    S --> D[Deduplicate<br/>address, link, photo]
    D --> A[Still online?]
    A --> T([Telegram cards<br/>per-recipient filters])
```

Collection and scoring are deterministic code. The language model handles the one thing code can't: facts written only in the free-text description. It runs once per listing, its answer is stored, and without an API key the rest of the pipeline still works.

- **Real cost.** "17,500 all included" and "17,500 + utilities + agency fee" look the same in a list. The card shows the first-year cost per person: rent, utilities when they are extra, and the agency fee spread over 12 months. The difference is 1,200–1,800 UAH a month. [`score.real_cost`](flathunt/score.py)
- **Walking time.** A straight line lies: near the railway 1 km on the map is 25 minutes on foot. The route distance comes from OSRM and the time is computed at 4.5 km/h. [`geo.py`](flathunt/geo.py)
- **Score.** Distance and price per person carry most of the weight. Smaller factors: owner or agency, floor, renovation, furniture, backup power, no agency fee, utilities included, layout (are the rooms separate), days listed and price drops. [`score.score`](flathunt/score.py)
- **Scam flags.** Seller account age (from OLX data), prepayment requests, refusal to show the flat, a price per m² 40% below the median, no photos, a phone number in the text. Flags lower the score by 8 or 20 points and the card names the reason. High-risk listings stay in the local report but never reach Telegram, and an account younger than three days is rejected outright. [`risk.py`](flathunt/risk.py)
- **Delivery.** Each recipient has their own room counts, minimum score and maximum walk, and a separate sent log, so adding a person doesn't resend anything to the others. Before sending, the listing is checked to be still online. [`notify.py`](flathunt/notify.py) · [`alive.py`](flathunt/alive.py)

## LLM step

The structured fields on listing sites don't hold what matters most for the decision. Whether utilities are included, how much the agency charges, the deposit, pets, a generator during blackouts, whether the rooms are separate: all of that lives in the description, written differently every time. [`llm.py`](flathunt/llm.py)

- **Structured output.** Gemini answers with a fixed JSON schema at temperature 0. Most fields are enums (included / separate / unknown), so the answer goes straight into filters and scoring without parsing prose. The prompt tells the model to take facts only from the text and to answer "unknown" otherwise.
- **Grounding check.** A claim the text doesn't support is thrown away. If the model says "no agency fee" or "utilities included" but none of the marker words for that claim appear in the description, the field goes back to "unknown". One deliberate exception: a listing posted by an owner has no agency fee by definition.
- **Address.** The regex parses the street first, because where it matches it's more precise. When it fails, the street and house number the model found are geocoded instead. On the first run this gave an address to 16 listings the regex couldn't read.
- **What it changes downstream.** The model's fields feed the real cost (utilities and agency fee), the score (no fee +5, backup power +4, walk-through rooms −20) and the hard filters. It also surfaced things no structured field has: "a flat in a dormitory" became a hard filter, and stove heating costs 15 points, a bath in the kitchen 10. The first demo card shows such a note: "no renovation, no washing machine, stove heating only".

## Engineering notes

The problems that were not obvious up front and how they were solved.

**Cloudflare filters by TLS fingerprint, not headers.** From Fedora a plain `requests` call to OLX got 200; from the `python:3.13-slim` container it got 403 from the same IP. Full browser headers didn't help. Debian's OpenSSL orders ciphers and extensions differently, and Cloudflare recognises the handshake. The scrapers use `curl_cffi` with `impersonate="chrome"`, which reproduces a real Chrome handshake. [`olx.py`](flathunt/olx.py)

**The public OSRM server silently answers walking requests by car.** The demo server only has the car profile, so a foot request came back with a duration three times too short. Only the road distance is taken from it, and the time is computed locally. It's an upper bound (a car can't cut through a courtyard) but much more honest than a straight line.

**A 1,000-requests-per-month API polled every 10 minutes.** DIM.RIA is the only source with house numbers and real coordinates, but its free key allows 1,000 requests a month and 30 an hour, and going over blocks the key. Polled with the other sources, search requests alone would use the month in three days. DIM.RIA runs on its own schedule, every request goes through a counter with hard caps, and a listing that's already been fetched is never requested again. [`budget.py`](flathunt/budget.py) · [`dimria.py`](flathunt/dimria.py)

**OLX coordinates are district centroids.** 80 listings had 17 distinct points. The street is parsed from the text (with Ukrainian case endings turned back into the nominative so the geocoder understands "на Садовій") and geocoded through Nominatim. When Nominatim's district doesn't match the one OLX reports, the house number is dropped and the point is marked as uncertain. A district-centre fallback is shown for reference but never used to filter.

**Source coordinates were being overwritten.** LUN and DIM.RIA return the building's own coordinates, but the geocoding step re-parsed the street from the description and replaced them. On a LUN sample this moved 9 of 12 cards, the worst by 9.8 km: one flat showed 142 minutes away and was rejected while it was 38. Points from a source are now marked and never recomputed, unless DIM.RIA reports they are blurred.

**Three layers of deduplication.** The same flat is posted by the owner and two agencies, and arrives from OLX directly and again through LUN. Listings match by normalised address with area, floor and price, then by link, then by a 64-bit dHash of the first photo, which joined spellings no normalisation would ("Шалом Алейхема" and "Шолома-Алейхема"). The owner's copy is kept, since it has no agency fee. The same photos at different addresses are a stolen-photo signal, but only when the prices differ; without that check there were four false accusations in 170 listings. [`store.py`](flathunt/store.py) · [`photo.py`](flathunt/photo.py)

**LUN was the most valuable source.** About 70% of its volume is aggregated from rieltor.ua, which the collector didn't see at all before. Its cards carry coordinates, the seller's phone, owner/agency, the fee, price history and a room category for every photo, so the card can say which rooms the listing doesn't show. The data is in the Next.js streamed payload (`self.__next_f`) and has to be reassembled first. [`lun.py`](flathunt/lun.py)

**Seller account age is the cheapest scam signal.** In one day three accounts with sequential IDs, all created that morning, posted six two-room flats at 18–20k UAH across different districts. In the whole database every listing from an account younger than three days belonged to that scheme, while 96% of the market came from accounts older than four months.

Every bug that reached production has a regression test: 65 tests, all offline. [`tests/test_regressions.py`](tests/test_regressions.py)

## Sources

| Source | How it's read | What it adds |
| --- | --- | --- |
| OLX | `__PRERENDERED_STATE__` of the search page: 40 full listings per request | Largest volume, seller account age |
| LUN | Next.js streamed payload | Coordinates, phone, agency fee, price history, photo categories |
| DIM.RIA | Official API under a request budget | House number and building coordinates |

## Setup

Python 3.12+ and [uv](https://docs.astral.sh/uv/). Only `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` are required; `GEMINI_API_KEY` and `RIA_API_KEY` enable description parsing and the DIM.RIA source. Search bands, the reference point and filters live in [`config.yaml`](config.yaml).

```bash
cp .env.example .env                       # fill in the Telegram token and chat id
uv sync
uv run flat-hunt collect --quiet --force   # collect everything, send nothing
uv run flat-hunt report                    # print the current top
uv run flat-hunt collect --seed --force    # mark the backlog as seen
uv run flat-hunt watch                     # loop: collect every 10 min, send new cards
```

Other commands: `stats`, `doctor`, `chatid`, `test`, `sync`. In production it ran with `docker compose up -d`, which keeps the SQLite database in a volume. An optional `MONGODB_URI` syncs the sent log and the geocoding cache between machines, so a VPS and a laptop never send the same flat twice.

Tests and lint:

```bash
uv run pytest -q
uv run ruff check flathunt tests
```

## Status

Finished. It found the flat and the collector no longer runs. Listing sites change their markup, so the scrapers may need updates before reuse. Built for personal use within each source's rate limits.

The stack: Python, SQLite, Gemini API, OSRM, Nominatim, Telegram Bot API, Docker, optional MongoDB.

## License

[MIT](LICENSE)
