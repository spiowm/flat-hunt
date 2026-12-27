<p align="center">
  <img src="docs/assets/bot-avatar.png" width="96" height="96" alt="Flat Hunt logo: a house under a magnifying glass">
</p>

<h1 align="center">flat-hunt</h1>

<p align="center">A Telegram bot and Mini App for renting a flat in Lviv. It reads every listing on OLX, LUN and DIM.RIA, shows each flat once, works out the real monthly cost and the walk to your university or work, warns about likely scams and writes only when something fits.</p>

<p align="center">
  <a href="https://github.com/spiowm/flat-hunt/actions/workflows/ci.yml"><img src="https://github.com/spiowm/flat-hunt/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

<p align="center"><a href="#what-it-does">What it does</a> · <a href="#how-it-works">How it works</a> · <a href="#llm-step">LLM step</a> · <a href="#engineering-notes">Engineering notes</a> · <a href="#setup">Setup</a></p>

## What it does

![Four screens of the Mini App: filters with a live count, the list, one flat compared with the market, and the map](docs/assets/app.webp)

- **All filters on one screen.** Who moves in, rooms, budget, place, districts, conditions. The button always shows how many flats fit right now, and the budget slider shows what such flats cost on average.
- **The real price.** "17,500 all included" and "17,500 + utilities + agency fee" look the same in a list. The card shows the monthly cost over the first year, split between flatmates.
- **The walk.** Minutes on foot to any place the person chose, along real streets. When a listing has no exact address, the card says so instead of inventing minutes.
- **One flat, one card.** The owner, three agencies and an aggregator post the same flat. It arrives once, and the owner's copy wins because it has no agency fee.
- **Two reasons for, two against.** "31% cheaper than similar ones in the district, no fee" and "top floor, nothing said about pets" instead of a score nobody can interpret.
- **Scam warnings.** New seller accounts, one photo for several flats, prepayment requests, impossible prices, and reports from other users.
- **Notifications on your terms.** At once or once a day, all or only the best, quiet at night, pause with one button. A saved flat reports a price drop or its disappearance.

The bot speaks Ukrainian. Everything works in the chat too, for those whose Telegram cannot open the Mini App.

### Where it comes from

The first version was a personal script. It ran for two weeks in August 2026, went through 1908 listings, sent 371 cards, and the flat I rented came from one of them.

## How it works

```mermaid
flowchart LR
    OLX[OLX<br/>JSON endpoint] --> F[(Facts<br/>SQLite)]
    LUN[LUN<br/>Next.js payload] --> F
    RIA[DIM.RIA<br/>catalogue state] --> F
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

One process runs the bot, the web app and the collector. Every ten minutes it reads the newest page of each list, and every three hours the complete lists, which is the only way to notice what has been taken down. A complete pass over Lviv is about 3,400 listings in under five minutes.

- **Facts and opinions are separate.** A row in `ads` holds only what is true for everybody. How well a flat fits is computed for each person from their preferences, so one pass serves any number of people. [`match.py`](flathunt/match.py) · [`prefs.py`](flathunt/prefs.py)
- **Junk goes first.** Under "flats" people post storage units, dormitories, daily rent and rooms in shared flats. [`config.yaml`](config.yaml)
- **Duplicates are merged, not dropped.** Listings are linked by URL, by address with the same numbers and by a perceptual hash of the first photo. Of 3,400 listings about 1,200 turned out to be copies. The canonical card inherits what the copies know: a phone, an exact address, photo categories. [`dedup.py`](flathunt/dedup.py)
- **Delivery checks reality.** Before a card is sent, the link is opened to see that the listing still exists, and the estimated walk is replaced with a routed one. [`delivery.py`](flathunt/bot/delivery.py)
- **Actions are logged, people are not.** Button presses go to an events table for 90 days, so it is visible which screens work. Typed texts and coordinates never get there, and `/delete` erases a person completely.

## LLM step

Whether utilities are included, how much the agency charges, the deposit, pets, a generator during blackouts: all of that lives in free text, written differently every time. [`llm.py`](flathunt/llm.py)

- **Paid once, and only when needed.** A description is parsed only if the flat fits at least one active person, the answer is stored for everybody, and a daily ceiling holds the budget. A thousand descriptions cost about $0.60 on Gemini Flash-Lite.
- **Structured output.** The model answers with a fixed JSON schema, mostly enums, so the answer goes straight into filters.
- **Grounding check.** A claim is thrown away when the description has none of the words that could support it. In a sample of fourteen descriptions the model got one fact wrong, "no backup power", and this check removes it.
- **Never over a fact.** What the site states in a field of its own is not replaced by a guess from the text.

Without a key this step is skipped and everything else works.

## Engineering notes

The problems that were not obvious up front and how they were solved.

**Rules have to be read against the whole market.** A full crawl showed what single examples had hidden. "40% below the median" marked 92 honest old flats, because new buildings set the median. "Listed for over a year" hid fifteen owners who renew the same listing after every tenant. "The same photo at another address" caught forty thieves, and all but three were one flat described by competing agencies with another street, area or number of rooms. And 126 copies on LUN walked around the main fraud check, because an aggregator does not show the seller's account. Each rule is now covered by a test with the real case. [`test_market.py`](tests/test_market.py)

**"Cheaper than similar ones" has to mean something.** Compared with the median for the number of rooms, every flat within a student's budget was a bargain. Rent grows almost in proportion to the area, so the comparison goes by square metre within the district: a studio at the median rate no longer looks like a deal. [`market.py`](flathunt/market.py)

**Seller account age is the cheapest scam signal.** In the same crawl 34 "owners" with accounts under a month old had descriptions in one style and prices just below the market. Accounts younger than three days are hidden outright, younger than a month are hidden as high risk.

**Cloudflare filters by TLS fingerprint, not headers.** From Fedora a plain `requests` call to OLX got 200; from a Debian container it got 403 from the same IP. Debian's OpenSSL orders ciphers differently, and Cloudflare recognises the handshake. The collectors use `curl_cffi`, which reproduces a real Chrome handshake.

**A point on the map is not always an address.** OLX gives the district centre, DIM.RIA blurs the point when the seller hides the house number, and LUN passes the district centre of OLX listings off as exact coordinates. Such points are recognised, the street is geocoded instead, and the interface shows a circle rather than a pin. [`geo.py`](flathunt/geo.py)

**The public OSRM server silently answers walking requests by car.** Routes come from the FOSSGIS server with a real foot profile. It allows a request a second, so a straight line with a detour factor filters the list, and the route is requested only for cards about to be shown. The factor was measured on 534 address pairs: 1.1 loses no flats, 1.3 loses up to 25.

**Missing from a page is not missing from the site.** Absence is counted per source and room count, only after a list has been read to the end, and only the second absence in a row removes a listing. Every shortcut here once hid half of the database.

**Signing up must not bring forty messages.** Whatever is on the market when filters are saved goes to the list, and only later arrivals are pushed.

There are 139 tests, all offline. Conversations run against the fake Telegram from `aiogram.test`. [`tests/`](tests)

## Sources

| Source | How it's read | What it adds |
| --- | --- | --- |
| OLX | JSON endpoint of the search page, 50 full listings per request | Largest volume, seller account age |
| LUN | Next.js streamed payload of list pages | rieltor.ua, structured addresses, phones, photo categories |
| DIM.RIA | `__INITIAL_STATE__` of catalogue pages | House numbers and building coordinates |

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
