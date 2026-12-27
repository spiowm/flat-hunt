import io

import pytest
from PIL import Image

from flathunt import photo


def picture(size=(640, 480), **save):
    image = Image.linear_gradient("L").rotate(35).resize(size).convert("RGB")
    out = io.BytesIO()
    image.save(out, **({"format": "JPEG"} | save))
    return out.getvalue()


@pytest.fixture()
def serve(monkeypatch):
    def install(content):
        class Answer:
            def raise_for_status(self):
                pass
        Answer.content = content
        monkeypatch.setattr(photo.requests, "get", lambda *a, **k: Answer())
    return install


def test_hash_survives_another_format_and_size(serve):
    hashes = []
    for content in (picture(), picture(quality=40), picture((200, 150), format="WEBP"), picture(format="PNG")):
        serve(content)
        hashes.append(photo.hash_url("http://x"))
    first, *others = (int(h, 16) for h in hashes)
    assert all((first ^ other).bit_count() <= photo.SAME for other in others)


def test_only_the_formats_of_photos_are_opened(serve):
    serve(picture(format="TIFF"))
    assert photo.hash_url("http://x") is None


def test_known_hash_does_not_change():
    """The hashes in the database must stay comparable after an update of Pillow."""
    image = Image.new("L", (9, 8))
    image.putdata([(x * 37 + y * 11) % 256 for y in range(8) for x in range(9)])
    assert photo.dhash(image) == "1020202040404040"


def test_a_broken_file_has_no_hash(serve):
    for content in (b"", b"<html>404</html>", picture()[:300]):
        serve(content)
        assert photo.hash_url("http://x") is None


def test_blank_placeholders_are_not_one_stolen_photo():
    assert photo.dhash(Image.new("RGB", (300, 200), "white")) is None


def test_a_picture_that_unpacks_into_a_gigabyte_is_not_opened(serve, monkeypatch):
    serve(picture((300, 200), format="PNG"))
    monkeypatch.setattr(photo, "MAX_PIXELS", 300 * 200 - 1)
    monkeypatch.setattr(Image.Image, "convert", lambda *a: pytest.fail("the pixels were read"))
    assert photo.hash_url("http://x") is None
