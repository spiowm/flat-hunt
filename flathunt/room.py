"""What a room listing says about the people.

A flat is rented whole, and a room comes with somebody already behind the
wall. So whom the landlord wants and who lives there decide more than the
number of square metres, and nobody has a field for it: all of this is read
from the text. The wording was checked against every room in Lviv on
27 December 2026, 79 on OLX and 7 on DIM.RIA.
"""
import re

# On OLX 21 rooms have 11-25 m², and from 28 m² up it is the whole flat
LARGEST_M2 = 25

GIRL = re.compile(r"\b(?:дівч|жін[ко]|жіноч|сусідк|співмешканк)")
BOY = re.compile(r"\b(?:хлоп|чолов|мужчин)")
# "Для дівчини", "візьму двох хлопців": the clause that names the tenant. It
# ends where the talk turns to those who live there already ("для дівчини, в
# іншій кімнаті проживає хлопець") or to those who are not wanted
ASKED = re.compile(r"(?<!не )\b(?:для|візьм\w*|беру(?:ть)?|шука\w*|розгля\w*|виключно|лише|тільки|перевага|"
                   r"під(?:сел|сил)\w*)\b(?:(?!не для|прожива|жив[еу]|мешка|\bінш)(?:[^.!?;\n]|\.\s*\())*")
WORKING, STUDYING = re.compile(r"\bпрацю"), re.compile(r"студент|навча")
ONE = re.compile(r"\b(?:1|одн[уоі]\w*|одного)\s+(?:[\w-]+\s+){0,2}(?:ос[оі]б|людин|дівч|жін|хлоп|чолов|мужчин|студент)"
                 r"|\bна одного\b")

OWNER = r"(?<!від )(?:власни[кц]|господ|господар|хазя)"
WITHOUT_OWNER = re.compile(rf"\bбез\s+(?:проживання\s+)?{OWNER}")
WITH_OWNER = re.compile(rf"\b(?:з|із|зі)\s+(?:\w+\s+)?{OWNER}|\b(?:прожива|жив[еу])[^.!?\n]*?\b{OWNER}"
                        rf"|\bпідсел[^.!?\n]*\bдо\s+(?:\w+\s+)?{OWNER}|кімнат\w*\s*[-–—:]\s*{OWNER}")
WALK_THROUGH = re.compile(r"(?<!не )\bпрохідн(?:а|у|ої|ій)\b")
# A place next to somebody else: "підселення в кімнату", "в кімнату до
# дівчинки", "місця в загальних кімнатах", "залежить від спального місця"
SHARED = re.compile(r"\bпідсел[^.!?\n]{0,15}\b[ву] кімнат|\bпідсел\w* до хл|\b[ву] кімнату до |"
                    r"\b[ву] (?:1|одній) кімнаті з |\bмісц\w* [ву] (?:\w+ )?кімнат|\bвід (?:\w+ )?місця\b")

WITH_OWNERS = "з господарями"


def area(square):
    """The area of the room, or None when the listing gives the area of the whole flat."""
    return square if square and square <= LARGEST_M2 else None


def _text(ad):
    return re.sub("[’ʼ`]", "'", f"{ad.get('title') or ''}\n{ad.get('description') or ''}".lower())


def asked(ad):
    """What is said about the tenant. In a title every such word is about the tenant."""
    text = _text(ad)
    return "\n".join([text.partition("\n")[0], *ASKED.findall(text)])


def _wanted(ad):
    text = asked(ad)
    girl, boy = bool(GIRL.search(text)), bool(BOY.search(text))
    who = None if girl == boy else "дівчину" if girl else "хлопця"
    return who, bool(WORKING.search(text)) and not STUDYING.search(text)


def for_one(ad):
    """Whether two people cannot live there: one person is wanted, or only girls, or only boys."""
    return _wanted(ad)[0] is not None or bool(ONE.search(asked(ad)))


def pros(ad):
    return ["без господарів"] if WITHOUT_OWNER.search(_text(ad)) else []


def cons(ad):
    """What to know before calling, the most important first."""
    text, out = _text(ad), []
    who, working = _wanted(ad)
    if who or working:
        out.append(f"шукають {who or 'людину'}" + (f", як{'ий' if who == 'хлопця' else 'а'} працює" if working else ""))
    if SHARED.search(text):
        out.append("схоже, це місце в спільній кімнаті")
    if WALK_THROUGH.search(text):
        out.append("кімната прохідна")
    if "гуртож" in f"{text} {(ad.get('house_type') or '').lower()}":
        out.append("у гуртожитку")
    if not pros(ad) and (WITH_OWNERS in (ad.get("restrictions") or "") or WITH_OWNER.search(text)):
        out.append(WITH_OWNERS)
    return out
