<p align="center">
  <img src="docs/assets/bot-avatar.png" width="96" height="96" alt="Flat Hunt logo: a house under a magnifying glass">
</p>

<h1 align="center">flat-hunt</h1>

<p align="center">A Telegram bot and Mini App for renting a flat or a room in Lviv. It reads the listings of OLX, LUN and DIM.RIA, shows each flat once, works out the real monthly cost and the walk to your university or work, warns about likely scams and writes only when something fits.</p>

<p align="center">
  <a href="https://github.com/spiowm/flat-hunt/actions/workflows/ci.yml"><img src="https://github.com/spiowm/flat-hunt/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

<p align="center"><b><a href="https://t.me/flat_hunt_ua_bot">Open the bot in Telegram</a></b></p>

<p align="center"><a href="#what-it-does">What it does</a> · <a href="#how-it-works">How it works</a> · <a href="#llm-step">LLM step</a> · <a href="#engineering-notes">Engineering notes</a> · <a href="#setup">Setup</a></p>

## What it does

![Four screens of the Mini App: filters with a live count, the list, one flat compared with the market, and the map](docs/assets/app.webp)

- **All filters on one screen.** Who moves in, rooms, budget, place, districts, conditions. The button always shows how many flats fit right now, and the budget slider shows what such flats cost on average.
- **A room, if a whole flat is too much.** Rooms from the "rooms" sections stand next to flats in the same filter, with a median of their own. The card says whom the landlord wants, whether the owners live there and whether the room is a walk-through, because no site has a field for it.
- **The real price.** "17,500 all included" and "17,500 + utilities + agency fee" look the same in a list. The card shows the monthly cost over the first year, split between flatmates.
- **The walk.** Minutes on foot to any place the person chose, along real streets. When a listing has no exact address, the card says so instead of inventing minutes.
- **One flat, one card.** The owner, three agencies and an aggregator post the same flat. It arrives once, as the cheapest of its listings with the agency fee counted, and the page links to all the others. One flat in the database is offered from 26,981 to 31,478 UAH.
- **Two reasons for, two against.** "31% cheaper than similar ones in the district, no fee" and "top floor, nothing said about pets" instead of a score nobody can interpret.
- **Scam warnings.** New seller accounts, one photo for several flats, prepayment requests, impossible prices, and reports from other users.
- **Notifications on your terms.** At once or once a day, all or only the best, quiet at night, pause with one button. A saved flat reports a price drop or its disappearance.

The bot speaks Ukrainian. The chat only brings news: a card can be saved or hidden right there, and the filters, the list and the map are in the Mini App.

### Where it comes from

The first version was a personal script. It ran for two weeks in August 2026, went through 1908 listings, sent 371 cards, and the flat I rented came from one of them.

## How it works

```mermaid
flowchart LR
    OLX[OLX<br/>JSON endpoint] --> F[(Facts<br/>SQLite)]
    LUN[LUN<br/>Next.js payload] --> F
    RIA[DIM.RIA<br/>catalogue state] --> F
    REL[Real Estate Lviv<br/>list pages, off by default] -.-> F
    F --> J[Judge<br/>junk, scams, duplicates,<br/>market median]
    J --> G[Geocode<br/>Nominatim]
    J --> LLM[[Gemini<br/>JSON schema, once per listing]]
    G --> M{Match<br/>per person}
    LLM --> M
    P[Preferences] --> M
    M --> A[Still online?<br/>walking route]
    A --> T([Telegram cards])
    M --> W([Mini App])
```

One process runs the bot, the web app and the collector. Every ten minutes it reads the newest page of each list, and every three hours the complete lists, which is the only way to notice what has been taken down. Each source has a pace of its own, and one that refuses is left alone for a while without disturbing the others. A complete pass over Lviv is about 3,700 listings in seven minutes.

- **Facts and opinions are separate.** A row in `ads` holds only what is true for everybody. How well a flat fits is computed for each person from their preferences, so one pass serves any number of people. [`match.py`](flathunt/match.py) · [`prefs.py`](flathunt/prefs.py)
- **Junk goes first.** Under "flats" people post storage units, dormitories, daily rent and rooms in shared flats. [`config.yaml`](config.yaml)
- **Duplicates are merged, not dropped.** Listings are linked by URL, by address with the same numbers, by the text of the description and by a perceptual hash of the first photo. Of 3,700 listings about 1,480 turned out to be copies. The card inherits what the copies know about the flat, an exact address or photo categories, but never what belongs to another seller. [`dedup.py`](flathunt/dedup.py)
- **Delivery checks reality.** Before a card is sent, the link is opened to see that the listing still exists, and the estimated walk is replaced with a routed one. [`delivery.py`](flathunt/bot/delivery.py)
- **Actions are logged, people are not.** Button presses go to an events table for 90 days, so it is visible which screens work. Typed texts and coordinates never get there, and `/delete` erases a person completely.

## LLM step

Whether utilities are included, how much the agency charges, the deposit, pets, a generator during blackouts: all of that lives in free text, written differently every time. [`llm.py`](flathunt/llm.py)

- **Paid once, and only when needed.** A description is parsed only if the flat fits at least one active person, the answer is stored for everybody, and a daily ceiling holds the budget. A thousand descriptions cost about $0.42 on Gemini 3.5 Flash-Lite. A model six times dearer, tried on the same forty descriptions, was no more accurate.
- **Structured output.** The model answers with a fixed JSON schema, mostly enums, so the answer goes straight into filters.
- **Grounding check.** A claim is thrown away when the description has none of the words that could support it. In a sample of fourteen descriptions the model got one fact wrong, "no backup power", and this check removes it.
- **Never over a fact.** What the site states in a field of its own is not replaced by a guess from the text.

Without a key this step is skipped and everything else works.

## Engineering notes

The problems that were not obvious up front and how they were solved.

**Rules have to be read against the whole market.** A full crawl showed what single examples had hidden. "40% below the median" marked 92 honest old flats, because new buildings set the median. "Listed for over a year" hid fifteen owners who renew the same listing after every tenant. "The same photo at another address" caught forty thieves, and all but three were one flat described by competing agencies with another street, area or number of rooms. And 126 copies on LUN walked around the main fraud check, because an aggregator does not show the seller's account. Each rule is now covered by a test with the real case. [`test_market.py`](tests/test_market.py)

**A copy knows the flat, not the seller.** Copies used to fill every gap of the shown listing. In a full crawl 181 phones and 163 statements about the fee came from a competing agency, so "no fee" stood under somebody else's offer. Now the facts of a listing are split in two, and the seller's part moves only between listings of one seller. [`store.py`](flathunt/store.py)

**The dollar rate looks like a discount.** Most rents are set in dollars and converted every day, so a saved flat got cheaper by forty hryvnias every other morning. A price change counts from two percent.

**"Cheaper than similar ones" has to mean something.** Compared with the median for the number of rooms, every flat within a student's budget was a bargain. Rent grows almost in proportion to the area, so the comparison goes by square metre within the district: a studio at the median rate no longer looks like a deal. [`market.py`](flathunt/market.py)

**A word means nothing outside its sentence.** "Adjoining bathroom" and "a closed yard with no through passage" marked half of the walk-through flats, and people who rent together never saw them: 252 flats became 128. "For one person or a couple" was read as a refusal to couples. Every such rule is now checked against all descriptions in the database, not against the example it was written for. [`layout.py`](flathunt/layout.py) · [`match.py`](flathunt/match.py)

**Seller account age is the cheapest scam signal.** In the same crawl 34 "owners" with accounts under a month old had descriptions in one style and prices just below the market. Accounts younger than three days are hidden outright, younger than a month are hidden as high risk. But accounts grow old: six of them, on the site for seven to ten months, kept 208 listings with template texts and photos taken from one another. A cheap flat is gone in days, so a seller whose every flat is below the market and stays there for months is hidden too. [`risk.py`](flathunt/risk.py)

**Cloudflare filters by TLS fingerprint, not headers.** From Fedora a plain `requests` call to OLX got 200; from a Debian container it got 403 from the same IP. Debian's OpenSSL orders ciphers differently, and Cloudflare recognises the handshake. The collectors use `curl_cffi`, which reproduces a real Chrome handshake.

**A point on the map is not always an address.** OLX gives the district centre, DIM.RIA blurs the point when the seller hides the house number, and LUN passes the district centre of OLX listings off as exact coordinates. Such points are recognised, the street is geocoded instead, and the interface shows a circle rather than a pin. And a geocoder answers a street without a house number with any piece of it, 1.2 km away on average over 646 known addresses. The middle of the flats already known on that street misses by 0.6. [`geo.py`](flathunt/geo.py)

**The public OSRM server silently answers walking requests by car.** Routes come from the FOSSGIS server with a real foot profile. It allows a request a second, so a straight line with a detour factor filters the list, and the route is requested only for cards about to be shown. The factor was measured on 534 address pairs: 1.1 loses no flats, 1.3 loses up to 25.

**Missing from a page is not missing from the site.** Absence is counted per source and room count, only after a list has been read to the end, and only the second absence in a row removes a listing. Every shortcut here once hid half of the database.

**A failure likes to look like an answer.** A site in trouble returns 200 with an empty page, which reads as "everything has been taken down". A geocoder timeout reads as "no such street". So a list much shorter than the last one proves nothing, and an address stays unplaced until the geocoder has really answered. LUN streams long texts apart from the listing and leaves a reference in their place: 397 of 1,406 descriptions were saved as `$66`, and nothing looked broken. [`pipeline.py`](flathunt/pipeline.py) · [`lun.py`](flathunt/lun.py)

**Signing up must not bring forty messages.** Whatever is on the market when filters are saved goes to the list, and only later arrivals are pushed.

There are 609 tests, all offline. Conversations run against the fake Telegram from `aiogram.test`. [`tests/`](tests)

## Sources

| Source | How it's read | What it adds |
| --- | --- | --- |
| OLX | JSON endpoint of the search page, 50 full listings per request | Largest volume, rooms, seller account age |
| LUN | Next.js streamed payload of list pages | rieltor.ua, structured addresses, phones, photo categories |
| DIM.RIA | `__INITIAL_STATE__` of catalogue pages | House numbers and building coordinates |
| Real Estate Lviv | HTML of the first list pages, once an hour | Agency listings, two in five of which are nowhere else. Off by default: the site answers hosted servers with a browser check |

## Setup

Python 3.12+ and [uv](https://docs.astral.sh/uv/). Only `TELEGRAM_TOKEN` is required; every variable is explained in [`.env.example`](.env.example).

```bash
cp .env.example .env            # the token from @BotFather
uv sync
uv run flat-hunt collect        # one pass, nothing is sent to anybody
uv run flat-hunt run            # the bot, the web app and the collector
uv run flat-hunt stats          # people, listings and sources in numbers
```

The first pass takes a few minutes, and addresses are geocoded over the next hour, the newest first.

Telegram opens Mini Apps only over HTTPS, so set `WEBAPP_URL` to a public address that leads to port 8080. Without it the bot asks its questions in the chat. For a server there is a `docker compose` file: one container, one volume with the database and logs, a health check that fails when the collector stops.

What people look for is stored in the database. [`config.yaml`](config.yaml) is for the operator: sources, intervals, junk words, spending limits.

```bash
uv run pytest -q
uv run ruff check flathunt tests
```

## Limits

Lviv only. Public geocoding and routing servers and a single SQLite file are enough for a circle of friends, not for a city, so the number of users is capped in the config. Listing sites change their markup, and the collectors follow. Built for non-commercial use within each source's rate limits.

The stack: Python, aiogram, aiohttp, SQLite, Gemini API, OSRM, Nominatim, Photon, MapLibre with OpenFreeMap, Docker.

## License

[MIT](LICENSE)
