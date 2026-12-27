# Design

The look of the web app inside Telegram (`flathunt/webapp/`). It should read as a part of Telegram with one colour of its own: plain surfaces, clear type, facts before decoration.

## Identity

- Logo: a white magnifying glass with a house on flat green, the same drawing as `docs/assets/bot-avatar.png`. Inline SVG symbol `#logo` in `index.html`. Used at 28 px next to the list title and at 56 px on the start screen and in the greeting.
- Accent: green. It marks the main action, the chosen option, the current tab and good news. Nothing else is green.

## Colours

Surfaces and text come from the Telegram theme, so the app follows any theme the person has. The fallbacks work in an ordinary browser.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `--tg-theme-bg-color`, `#ffffff` | `--tg-theme-bg-color`, `#17212b` | page, bars, sheets |
| `--surface` | `--tg-theme-secondary-bg-color`, `#f1f2f4` | same, `#232e3c` | options, fields, photo placeholders |
| `--text` | `--tg-theme-text-color`, `#1a1a1a` | same, `#f5f5f5` | main text |
| `--muted` | 68% text + 32% bg | same | secondary text |
| `--line` | 16% text + 84% bg | same | borders and dividers |
| `--accent` | `#238069` | `#26836b` | fill under white text |
| `--accent-text` | `#1b6b57` | `#63c9ab` | green text and icons on the page |
| `--warn` | `#8f5200` | `#e3ab4f` | drawbacks, a price that is too good |
| `--danger` | `#b3261e` | `#ff8a80` | signs of fraud, a listing taken down |

- The Telegram hint colour is not used for text: in many themes it is under 4.5:1.
- Status is never shown by colour alone, there is always an icon or a word.
- Text contrast is at least 4.5:1 in both themes.

## Type

System font. 16/1.45 for text, 14 for hints, 12 for tab labels, 17/600 for section headings, 20/600 for the price in a list, 26/600 for the price of an open listing. Two weights: 400 and 600. Sentence case everywhere. Prices use tabular figures and a non-breaking space: `17 500 ₴`. Estimates are rounded to hundreds and marked: `≈ 24 700 ₴`.

Phones enlarge text up to 200%. Words stay whole then: the options go into fewer columns and the switch in the header moves to its own line.

## Space and shape

- Side margin 16 px, content no wider than 640 px. Steps: 4, 8, 12, 16, 20.
- Sections are separated by space and a 1 px line, not by boxes.
- Radius 8 px for controls and photos, 4 px for small labels.
- A shadow only on the message over the page.
- Touch targets are at least 44 × 44 px. The bottom bars add the safe area.

## Components

- **Option** (`.chip`): a real radio or checkbox under a drawn label. Chosen: accent fill. In the toolbar above a list: accent outline, so that it does not compete with the photos.
- **Switch**: one condition that is on or off.
- **Button** (`.btn`): outline by default. `.main` is filled, one per screen, and it says what will happen: "Показати 143 квартири".
- **Card**: photo, price, real cost, facts, address, way on foot, at most two reasons for and two against. No frame.
- **Other listings** (`.copies`): the same flat elsewhere, a price and a site per row, cheapest first. The whole row opens the site.
- **Price scale**: what flats of this size usually cost in the middle, the flat as a dot, ends at ±50%.
- **Map**: a filled tag is an exact house, an outlined one is only a street, a circle is a group, a flag on a stem is the person's own place. A flat known only by its district, or without a point, is counted in words and never drawn.
- **Message** (`#toast`): what has happened, with the way back when there is one.
- **Icons**: Lucide, 1.75 stroke. The Google Maps route is the only brand icon.

## Rules

- Say only what is known. `~` before minutes when the house or the route is not exact, "Адреси немає" instead of a guess, a circle instead of a point.
- Address the person as "ти", neutral about gender, short, no exclamation marks.
- Every empty and failed state says what to do next.
- No gradients, glass, glow, emoji or decorative shapes.
- Motion only as an answer to an action. `prefers-reduced-motion` turns it off.
- Texts of listings come from strangers: text nodes only, links only over https.
