"""What a collector returns."""
from dataclasses import dataclass, field


@dataclass
class Found:
    ads: list[dict] = field(default_factory=list)
    # The whole list was read, so a listing that is not here has been removed
    complete: bool = False

    @property
    def live(self):
        return [ad["id"] for ad in self.ads]
