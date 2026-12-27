"""Answers of the sites: trimmed copies of the real ones of 27 December 2026."""
import json

from flathunt import lun


def lun_card(ext_id=1, **over):
    return {"id": ext_id, "urlRaw": f"https://rieltor.ua/lvov/flats-rent/view/{ext_id}/", "price": 850,
            "currency": "usd", "roomCount": 1, "areaTotal": 45, "floor": 14, "floorCount": 23,
            "insertTime": "2026-12-27T18:40:21", "header": "В'ячеслава Чорновола просп., 69-А",
            "text": "Світла квартира", "site": {"displayName": "rieltor.ua"},
            "location": [24.018, 49.861], "images": []} | over


def lun_page(cards, total=1, rows=""):
    realties = json.dumps({"residentialComplexCards": [], "cards": cards, "totalGroupedCount": total},
                          ensure_ascii=False, separators=(",", ":"))
    payload = f'64:["$","div",null,{{}}]\n{rows}5:["$","$L65",null,{{"realties":{realties}}}]\n'
    return f"<html><script>self.__next_f.push([1,{json.dumps(payload, ensure_ascii=False)}])</script></html>"


def text_row(key, text):
    return f"{key}:T{len(text.encode()):x},{text}"


def test_lun_long_description_is_read_from_its_own_row():
    """28% of the descriptions were stored as "$66", so nothing was ever found in them."""
    first, second = "🏡 Квартира на вул. Новий Світ. " * 40, "Подобово!\n66:T5,не рядок " * 50
    page = lun_page([lun_card(1, text="$66"), lun_card(2, text="$67"), lun_card(3, text="$100 на місяць")],
                    rows=text_row("66", first) + text_row("67", second))
    assert [c["text"] for c in lun._cards_from_html(page)] == [first, second, "$100 на місяць"]
