"""Offline discovery picks with IMDb identifiers for the normal detail pipeline."""
from __future__ import annotations

from datetime import datetime, timezone
from itertools import zip_longest
from typing import TYPE_CHECKING, Iterable, NamedTuple

if TYPE_CHECKING:
    from .service import TitleItem


class _Pick(NamedTuple):
    imdb: str
    title: str
    persian: str
    year: int
    minutes: int  # Typical episode length for shows
    rating: float  # IMDb snapshot via Cinemeta, December 2026
    genres: str
    seasons: tuple[int, ...] = ()  # Leave empty for live season lookup
    status: str = "finished"


_FILMS = (
    _Pick("tt12042730", "Project Hail Mary", "پروژه هیل مری", 2026, 157, 8.2, "علمی‌تخیلی، ماجراجویی، درام"),
    _Pick("tt15239678", "Dune: Part Two", "تلماسه: بخش دوم", 2024, 167, 8.4, "علمی‌تخیلی، اکشن، ماجراجویی"),
    _Pick("tt31193180", "Sinners", "گناهکاران", 2025, 138, 7.5, "ترسناک، درام، هیجان‌انگیز"),
    _Pick("tt15398776", "Oppenheimer", "اوپنهایمر", 2023, 181, 8.2, "بیوگرافی، درام، تاریخی"),
    _Pick("tt6710474", "Everything Everywhere All at Once", "همه‌چیز همه‌جا به یکباره", 2022, 139, 7.7, "اکشن، کمدی، علمی‌تخیلی"),
    _Pick("tt1160419", "Dune", "تلماسه", 2021, 155, 8.0, "ماجراجویی، علمی‌تخیلی، درام"),
    _Pick("tt22022452", "Inside Out 2", "درون و بیرون ۲", 2024, 96, 7.5, "انیمیشن، خانوادگی، کمدی"),
    _Pick("tt1745960", "Top Gun: Maverick", "تاپ گان: ماوریک", 2022, 131, 8.2, "اکشن، درام"),
    _Pick("tt1517268", "Barbie", "باربی", 2023, 114, 6.8, "کمدی، فانتزی، ماجراجویی"),
    _Pick("tt10872600", "Spider-Man: No Way Home", "مرد عنکبوتی: راهی به خانه نیست", 2021, 148, 8.1, "اکشن، ماجراجویی، فانتزی"),

    _Pick("tt0111161", "The Shawshank Redemption", "رستگاری در شاوشنک", 1994, 142, 9.3, "درام"),
    _Pick("tt0068646", "The Godfather", "پدرخوانده", 1972, 175, 9.2, "جنایی، درام"),
    _Pick("tt0050083", "12 Angry Men", "۱۲ مرد خشمگین", 1957, 96, 9.0, "جنایی، درام"),
    _Pick("tt0133093", "The Matrix", "ماتریکس", 1999, 136, 8.7, "اکشن، علمی‌تخیلی"),
    _Pick("tt0468569", "The Dark Knight", "شوالیه تاریکی", 2008, 152, 9.1, "اکشن، جنایی، درام"),
    _Pick("tt0118849", "Children of Heaven", "بچه‌های آسمان", 1997, 89, 8.2, "ایرانی، خانوادگی، درام"),
    _Pick("tt0034583", "Casablanca", "کازابلانکا", 1942, 102, 8.5, "عاشقانه، درام، جنگی"),
    _Pick("tt0120737", "The Lord of the Rings: The Fellowship of the Ring", "ارباب حلقه‌ها: یاران حلقه", 2001, 178, 8.9, "فانتزی، ماجراجویی، اکشن"),
    _Pick("tt0114709", "Toy Story", "داستان اسباب‌بازی", 1995, 81, 8.3, "انیمیشن، خانوادگی، کمدی"),
    _Pick("tt0110912", "Pulp Fiction", "داستان عامه‌پسند", 1994, 154, 8.8, "جنایی، درام"),
    _Pick("tt0078748", "Alien", "بیگانه", 1979, 117, 8.4, "ترسناک، علمی‌تخیلی"),
    _Pick("tt0088763", "Back to the Future", "بازگشت به آینده", 1985, 116, 8.5, "علمی‌تخیلی، کمدی، ماجراجویی"),

    _Pick("tt0816692", "Interstellar", "میان‌ستاره‌ای", 2014, 169, 8.7, "علمی‌تخیلی، درام، ماجراجویی"),
    _Pick("tt1375666", "Inception", "تلقین", 2010, 148, 8.8, "علمی‌تخیلی، اکشن، هیجان‌انگیز"),
    _Pick("tt1832382", "A Separation", "جدایی نادر از سیمین", 2011, 123, 8.3, "ایرانی، درام"),
    _Pick("tt6751668", "Parasite", "انگل", 2019, 132, 8.5, "درام، هیجان‌انگیز، کمدی"),
    _Pick("tt2582802", "Whiplash", "ویپلش", 2014, 106, 8.5, "درام، موسیقی"),
    _Pick("tt3783958", "La La Land", "لالا لند", 2016, 128, 8.0, "عاشقانه، درام، موسیقی"),
    _Pick("tt2948372", "Soul", "روح", 2020, 100, 8.0, "انیمیشن، خانوادگی، فانتزی"),
)

_SERIES = (
    _Pick("tt27497448", "A Knight of the Seven Kingdoms", "شوالیه هفت پادشاهی", 2026, 37, 8.6, "فانتزی، اکشن، درام", status="ongoing"),
    _Pick("tt11280740", "Severance", "جداسازی", 2022, 49, 8.6, "معمایی، علمی‌تخیلی، هیجان‌انگیز", status="ongoing"),
    _Pick("tt31938062", "The Pitt", "پیت", 2025, 48, 8.9, "درام، پزشکی", status="ongoing"),
    _Pick("tt10919420", "Squid Game", "بازی مرکب", 2021, 59, 7.9, "هیجان‌انگیز، درام، اکشن", (9, 7, 6)),
    _Pick("tt3581920", "The Last of Us", "آخرین بازمانده از ما", 2023, 56, 8.4, "درام، ترسناک، ماجراجویی", status="ongoing"),
    _Pick("tt14186672", "Landman", "لندمن", 2024, 55, 8.2, "درام", status="ongoing"),
    _Pick("tt13443470", "Wednesday", "ونزدی", 2022, 54, 8.0, "معمایی، فانتزی، کمدی", status="ongoing"),
    _Pick("tt13623580", "Reservation Dogs", "سگ‌های رزرویشن", 2021, 28, 8.3, "درام، کمدی", (8, 10, 10)),
    _Pick("tt13406094", "The White Lotus", "نیلوفر سفید", 2021, 61, 8.0, "درام، کمدی، معمایی", status="ongoing"),
    _Pick("tt14452776", "The Bear", "خرس", 2022, 35, 8.5, "درام، کمدی"),

    _Pick("tt0903747", "Breaking Bad", "بریکینگ بد", 2008, 49, 9.5, "جنایی، درام، هیجان‌انگیز", (7, 13, 13, 13, 16)),
    _Pick("tt0108778", "Friends", "دوستان", 1994, 22, 8.8, "کمدی، عاشقانه", (24, 24, 25, 24, 24, 25, 24, 24, 24, 18)),
    _Pick("tt0141842", "The Sopranos", "سوپرانوز", 1999, 54, 9.2, "جنایی، درام", (13, 13, 13, 13, 13, 21)),
    _Pick("tt0306414", "The Wire", "شنود", 2002, 59, 9.3, "جنایی، درام", (13, 12, 12, 13, 10)),
    _Pick("tt0386676", "The Office", "اداره", 2005, 22, 9.0, "کمدی"),
    _Pick("tt0412142", "House", "دکتر هاوس", 2004, 44, 8.7, "درام، معمایی، پزشکی", (22, 24, 24, 16, 24, 22, 23, 22)),
    _Pick("tt0185906", "Band of Brothers", "جوخه برادران", 2001, 63, 9.4, "تاریخی، جنگی، درام", (10,)),
    _Pick("tt0098904", "Seinfeld", "ساینفلد", 1989, 22, 8.8, "کمدی"),
    _Pick("tt0411008", "Lost", "گمشده", 2004, 44, 8.3, "معمایی، ماجراجویی، علمی‌تخیلی"),
    _Pick("tt0795176", "Planet Earth", "سیاره زمین", 2006, 59, 9.4, "مستند، طبیعت", (11,)),

    _Pick("tt0944947", "Game of Thrones", "بازی تاج و تخت", 2011, 57, 9.2, "فانتزی، درام، ماجراجویی", (10, 10, 10, 10, 10, 10, 7, 6)),
    _Pick("tt1475582", "Sherlock", "شرلوک", 2010, 88, 9.0, "جنایی، معمایی، درام", (3, 3, 3, 3)),
    _Pick("tt7366338", "Chernobyl", "چرنوبیل", 2019, 65, 9.3, "تاریخی، درام", (5,)),
    _Pick("tt5753856", "Dark", "تاریک", 2017, 56, 8.7, "علمی‌تخیلی، معمایی، درام", (10, 8, 8)),
    _Pick("tt3032476", "Better Call Saul", "بهتره با سال تماس بگیری", 2015, 50, 9.0, "جنایی، درام", (10, 10, 10, 10, 10, 13)),
    _Pick("tt2707408", "Narcos", "نارکوس", 2015, 52, 8.7, "جنایی، درام، بیوگرافی", (10, 10, 10)),
    _Pick("tt4574334", "Stranger Things", "چیزهای عجیب", 2016, 65, 8.6, "علمی‌تخیلی، ترسناک، معمایی", (8, 9, 8, 9, 8)),
)

_ANIME = (
    _Pick("tt22248376", "Frieren: Beyond Journey's End", "فریرن: فراتر از پایان سفر", 2023, 25, 8.9, "فانتزی، ماجراجویی، درام", status="ongoing"),
    _Pick("tt32536168", "Sentenced to Be a Hero", "محکوم به قهرمان بودن", 2026, 28, 7.9, "فانتزی، اکشن", status="ongoing"),
    _Pick("tt33028568", "The Summer Hikaru Died", "تابستانی که هیکارو مرد", 2025, 23, 7.9, "ترسناک، معمایی، درام", status="ongoing"),
    _Pick("tt30217403", "Dandadan", "دان‌دادان", 2024, 24, 8.3, "اکشن، کمدی، علمی‌تخیلی", status="ongoing"),
    _Pick("tt13706018", "Spy x Family", "جاسوس و خانواده", 2022, 24, 8.2, "اکشن، کمدی، خانوادگی", status="ongoing"),
    _Pick("tt14134550", "Odd Taxi", "تاکسی عجیب", 2021, 24, 8.3, "معمایی، جنایی، درام", (13,)),
    _Pick("tt26737616", "Pluto", "پلوتو", 2023, 62, 8.1, "علمی‌تخیلی، معمایی، درام", (8,)),
    _Pick("tt26743760", "The Apothecary Diaries", "خاطرات یک داروساز", 2023, 24, 8.6, "تاریخی، معمایی، درام", status="ongoing"),
    _Pick("tt21209876", "Solo Leveling", "سولو لولینگ", 2024, 24, 8.5, "اکشن، فانتزی، ماجراجویی", status="ongoing"),
    _Pick("tt21621494", "Delicious in Dungeon", "خوشمزه در سیاهچال", 2024, 26, 8.1, "فانتزی، ماجراجویی، کمدی", status="ongoing"),
    _Pick("tt12590266", "Cyberpunk: Edgerunners", "سایبرپانک: اج‌رانرز", 2022, 27, 8.3, "علمی‌تخیلی، اکشن، درام", status="ongoing"),

    _Pick("tt0877057", "Death Note", "دفترچه مرگ", 2006, 24, 8.9, "معمایی، جنایی، هیجان‌انگیز", (37,)),
    _Pick("tt0213338", "Cowboy Bebop", "کابوی بیباپ", 1998, 24, 8.9, "علمی‌تخیلی، اکشن، ماجراجویی", (26,)),
    _Pick("tt1355642", "Fullmetal Alchemist: Brotherhood", "کیمیاگر تمام‌فلزی: برادری", 2009, 24, 9.1, "فانتزی، اکشن، ماجراجویی", (64,)),
    _Pick("tt0434706", "Monster", "هیولا", 2004, 24, 8.8, "معمایی، جنایی، هیجان‌انگیز", (74,)),
    _Pick("tt0112159", "Neon Genesis Evangelion", "نئون جنسیس اوانگلیون", 1995, 24, 8.5, "علمی‌تخیلی، اکشن، درام", (26,)),
    _Pick("tt0421357", "Fullmetal Alchemist", "کیمیاگر تمام‌فلزی", 2003, 24, 8.5, "فانتزی، اکشن، ماجراجویی", (51,)),
    _Pick("tt0409591", "Naruto", "ناروتو", 2002, 24, 8.4, "اکشن، ماجراجویی، فانتزی"),
    _Pick("tt0994314", "Code Geass: Lelouch of the Rebellion", "کد گیاس: لولوش شورشی", 2006, 25, 8.7, "اکشن، علمی‌تخیلی، درام", (25, 25)),
    _Pick("tt0988824", "Naruto: Shippuden", "ناروتو شیپودن", 2007, 23, 8.7, "اکشن، ماجراجویی، فانتزی"),
    _Pick("tt0388629", "One Piece", "وان پیس", 1999, 25, 9.0, "ماجراجویی، اکشن، فانتزی", status="ongoing"),

    _Pick("tt2560140", "Attack on Titan", "حمله به تایتان", 2013, 25, 9.1, "اکشن، درام، فانتزی"),
    _Pick("tt4508902", "One Punch Man", "مرد تک‌مشتی", 2015, 24, 8.6, "اکشن، کمدی، علمی‌تخیلی", status="ongoing"),
    _Pick("tt5897304", "Mob Psycho 100", "موب سایکو ۱۰۰", 2016, 24, 8.5, "اکشن، کمدی، فانتزی", (12, 13, 12)),
    _Pick("tt5249462", "Erased", "پاک‌شده", 2016, 23, 8.4, "معمایی، هیجان‌انگیز، درام", (12,)),
    _Pick("tt9335498", "Demon Slayer: Kimetsu no Yaiba", "شیطان‌کش", 2019, 24, 8.5, "اکشن، فانتزی، ماجراجویی", (26, 18, 11, 8)),
    _Pick("tt12343534", "Jujutsu Kaisen", "جوجوتسو کایسن", 2020, 24, 8.5, "فانتزی، اکشن، ترسناک", status="ongoing"),
    _Pick("tt10233448", "Vinland Saga", "حماسه وینلند", 2019, 24, 8.9, "تاریخی، اکشن، ماجراجویی", (24, 24)),
)

_KINDS = ("فیلم", "سریال", "انیمه")


def curated_titles() -> list[TitleItem]:
    """Build independent, ready-to-browse records without fetching or caching data."""
    from .service import TitleItem, make_slug

    return balanced_titles(
        TitleItem(
            slug=make_slug(imdb_id=pick.imdb), imdb_id=pick.imdb,
            title_en=pick.title, title_fa=pick.persian, kind=kind, year=str(pick.year),
            genres=("انیمه، انیمیشن، " if kind == "انیمه" else "") + pick.genres,
            imdb_rating=f"{pick.rating:.1f}/10", runtime_minutes=pick.minutes,
            status=pick.status, seasons=pick.seasons,
        )
        for kind, picks in zip(_KINDS, (_FILMS, _SERIES, _ANIME), strict=True)
        for pick in picks
    )


def balanced_titles(items: Iterable[TitleItem]) -> list[TitleItem]:
    """Rotate recent, classic, middle and unknown buckets in incoming rank order."""
    current = datetime.now(timezone.utc).year
    buckets: dict[tuple[str, str], list[TitleItem]] = {
        (era, kind): [] for era in ("recent", "classic", "middle") for kind in _KINDS
    }
    unknown: list[TitleItem] = []
    for item in items:
        prefix = (item.year or "").strip()[:4]
        year = int(prefix) if len(prefix) == 4 and prefix.isdecimal() else 0
        if item.kind not in _KINDS or not 1888 <= year <= current:
            unknown.append(item)
            continue
        era = "classic" if year < 2010 else "middle" if year <= 2020 else "recent"
        buckets[era, item.kind].append(item)

    return [item for row in zip_longest(*buckets.values(), unknown) for item in row if item is not None]
