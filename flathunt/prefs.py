"""What one person is looking for.

Everything personal lives here and nowhere else: a listing row holds facts
about the flat, and how well it fits is computed per user from these fields.
"""
import json
from dataclasses import asdict, dataclass, field, fields

SOLO, COUPLE, FAMILY, FRIENDS = "solo", "couple", "family", "friends"
HOUSEHOLDS = (SOLO, COUPLE, FAMILY, FRIENDS)

# A room in somebody's flat is one more size to choose, so the medians, the
# search for removed listings and the filters need nothing special. The price is
# that this zero is an answer: check `is None`, never `if rooms`
ROOM = 0
ROOMS = (ROOM, 1, 2, 3, 4)    # 4 means "four or more"

# How picky the notifications are. The number is the lowest score that is sent.
QUALITY = {"all": 0, "good": 45, "top": 65}

INSTANT, DAILY = "instant", "daily"

DISTRICTS = ("Галицький", "Франківський", "Шевченківський", "Личаківський", "Залізничний", "Сихівський")
FLAGS = ("pets", "owner_only", "no_fee", "power", "separate", "quiet")


@dataclass
class Prefs:
    rooms: list[int] = field(default_factory=list)
    price_min: int | None = None
    price_max: int | None = None
    household: str = SOLO
    people: int = 1
    place_name: str | None = None
    place_lat: float | None = None
    place_lon: float | None = None
    max_walk: int | None = None
    districts: list[str] = field(default_factory=list)     # empty means the whole city
    pets: bool = False
    owner_only: bool = False
    no_fee: bool = False
    power: bool = False
    separate: bool = False
    quality: str = "good"
    schedule: str = INSTANT
    quiet: bool = True

    @property
    def has_place(self):
        return self.place_lat is not None and self.place_lon is not None

    @property
    def ready(self):
        """Rooms and budget are the only answers a search cannot do without."""
        return bool(self.rooms) and self.price_max is not None

    @property
    def min_score(self):
        return QUALITY.get(self.quality, QUALITY["good"])

    def set_household(self, kind, people=None):
        """Who moves in decides several answers at once, so they are not asked separately."""
        self.household = kind
        self.people = people or {SOLO: 1, COUPLE: 2, FAMILY: 3, FRIENDS: 2}[kind]
        # Friends live one per room, so walk-through rooms do not work for them
        self.separate = kind == FRIENDS

    @property
    def payers(self):
        """How many people split the rent. A family pays as one."""
        return self.people if self.household in (FRIENDS, COUPLE) else 1

    @classmethod
    def clean(cls, data):
        """Preferences sent by the web app. Raises ValueError on anything out of range.

        The page is ours, but the request can come from anywhere.
        """
        if not isinstance(data, dict):
            raise ValueError("preferences")

        def number(key, low, high, kind=int):
            value = data.get(key)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
                raise ValueError(key)
            return kind(value)

        def one_of(key, allowed, default):
            value = data.get(key, default)
            if not isinstance(value, str) or value not in allowed:
                raise ValueError(key)
            return value

        def some_of(key, allowed):
            value = data.get(key) or []
            if not isinstance(value, list) or any(type(v) not in (int, str) or v not in allowed for v in value):
                raise ValueError(key)
            return sorted(set(value))

        prefs = cls(
            rooms=some_of("rooms", ROOMS),
            price_min=number("price_min", 0, 500_000) or None,
            price_max=number("price_max", 1000, 500_000),
            household=one_of("household", HOUSEHOLDS, SOLO),
            people=number("people", 1, 8) or 1,
            place_lat=number("place_lat", 49, 51, float),
            place_lon=number("place_lon", 23, 25, float),
            max_walk=number("max_walk", 5, 180),
            districts=some_of("districts", DISTRICTS),
            quality=one_of("quality", QUALITY, "good"),
            schedule=one_of("schedule", (INSTANT, DAILY), INSTANT),
            **{flag: bool(data.get(flag)) for flag in FLAGS},
        )
        if prefs.has_place:
            prefs.place_name = str(data.get("place_name") or "моя точка")[:80]
        else:
            prefs.place_lat = prefs.place_lon = prefs.max_walk = None
        if prefs.price_min and prefs.price_max and prefs.price_min > prefs.price_max:
            prefs.price_min, prefs.price_max = prefs.price_max, prefs.price_min
        return prefs

    def dumps(self):
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def loads(cls, raw):
        """Unknown keys are dropped and missing ones get defaults, so old rows survive new fields."""
        data = json.loads(raw) if raw else {}
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})
