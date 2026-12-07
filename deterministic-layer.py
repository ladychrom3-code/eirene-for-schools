# ---- Deterministic teaching + arithmetic layer (K-4) ----
import re
# The 3B model cannot reliably count, bind a bare-number student answer to
# the right question, or end every reply with a question. This layer checks
# Eirene's reply with plain Python and fixes it before it reaches the
# student. It only acts on patterns it can compute exactly; everything else
# passes through untouched.
from decimal import Decimal
from fractions import Fraction

_WORD_NUM = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100,
}


def _dec(s):
    try:
        return Decimal(str(s))
    except Exception:
        return None


def _fmt_dec(d):
    # Decimal -> plain string, no trailing zeros ("5.75", "12", "33").
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _fmt_frac(fr):
    if fr.denominator == 1:
        return str(fr.numerator)
    return "%d/%d" % (fr.numerator, fr.denominator)


_SEASONS = ["winter", "spring", "summer", "fall"]  # cycle order


def _norm_season(s):
    """'autumn' == 'fall'; anything else lowercased as-is."""
    s = (s or "").strip().lower()
    return "fall" if s == "autumn" else s


def _season_in(text):
    """The (first) season name in text, normalized, or None."""
    m = re.search(r"\b(winter|spring|summer|fall|autumn)\b", (text or "").lower())
    return _norm_season(m.group(1)) if m else None


def _split_sentences(text):
    """Split text into sentences on '. ', '! ' or '? ' (and newlines).
    Used for BOTH sides of a follow-up: the question she just asked
    (last sentence) and the answer part (before the follow-up question).
    Splitting only on '. ' mis-binds when a statement ends in '!'
    ("So, 2 + 1 is 3! Now you try: what is 2 + 2?" — the question is
    2 + 2, but '. '-only splitting keeps the whole thing and the
    arithmetic in the earlier sentence wins). Decimal points ("3.5")
    and times ("9:45") have no space after them, so they never split."""
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _count_on(start, steps):
    # Counting ON from start by `steps`: the list must NOT include start.
    # 7 + 5 -> "8, 9, 10, 11, 12" (5 numbers, ends at 12).
    return ", ".join(str(start + i) for i in range(1, steps + 1))


def _count_down(start, steps):
    return ", ".join(str(start - i) for i in range(1, steps + 1))


def _numbers_in(text):
    """All numbers (digits, decimals, fractions, number words) in TEXT
    ORDER — so the last number is the one the sentence ends on, not a
    word-number that appeared earlier ("Count one more, 9" -> 9, not 1)."""
    out = []
    for m in re.finditer(r"\d+/\d+|\d+(?:\.\d+)?|[a-z]+", (text or "").lower()):
        tok = m.group(0)
        if "/" in tok:
            try:
                out.append(Fraction(tok))
            except Exception:
                pass
        elif tok[0].isdigit():
            d = _dec(tok)
            if d is not None:
                out.append(d)
        elif tok in _WORD_NUM:
            out.append(Decimal(_WORD_NUM[tok]))
    return out


def _parse_duration(text):
    """'1 hour 30 minutes' -> 90 (total minutes); '45 minutes' -> 45;
    'an hour and a half' -> 90; 'half an hour' -> 30. None if no duration."""
    t = (text or "").lower()
    if "hour and a half" in t or "an hour and a half" in t:
        return Decimal(90)
    if "half an hour" in t:
        return Decimal(30)
    m = re.findall(r"(\d+)\s*hours?\s*(?:(\d+)\s*minutes?)?", t)
    if m:
        h, mins = m[-1]
        return Decimal(int(h) * 60 + int(mins or 0))
    m = re.findall(r"(\d+)\s*minutes", t)
    if m:
        return Decimal(int(m[-1]))
    return None


def _last_number(text):
    nums = _numbers_in(text)
    return nums[-1] if nums else None


_FRAC_DENOM = {"half": 2, "halves": 2, "quarter": 4, "quarters": 4,
               "third": 3, "thirds": 3, "fourth": 4, "fourths": 4,
               "fifth": 5, "fifths": 5, "sixth": 6, "sixths": 6,
               "eighth": 8, "eighths": 8}


def _word_frac(s):
    """'one half' -> Fraction(1, 2); 'three quarters' -> Fraction(3, 4)."""
    parts = (s or "").strip().split()
    if len(parts) != 2:
        return None
    num = _WORD_NUM.get(parts[0])
    den = _FRAC_DENOM.get(parts[1])
    if num is None or den is None:
        return None
    return Fraction(num, den)


def _frac_add_result(f1, f2):
    from math import gcd
    fr = f1 + f2
    lcm = f1.denominator * f2.denominator // gcd(f1.denominator, f2.denominator)
    n1 = f1.numerator * lcm // f1.denominator
    n2 = f2.numerator * lcm // f2.denominator
    work = ("%s is the same as %d/%d. %d/%d + %d/%d = %s."
            % (_fmt_frac(f1), n1, lcm, n1, lcm, n2, lcm, _fmt_frac(fr)))
    return {"kind": "fracadd", "value": fr, "value_str": _fmt_frac(fr),
            "problem": "%s + %s" % (_fmt_frac(f1), _fmt_frac(f2)),
            "working": work,
            "answer_sentence": "%s plus %s is %s." % (_fmt_frac(f1), _fmt_frac(f2), _fmt_frac(fr)),
            "followup": "Now you try: what is 1/4 + 1/4?"}


def compute_answer(q):
    """Parse a K-4 question. Returns a dict or None if not computable.

    Keys: kind, value (Decimal/Fraction/str), value_str, problem,
    working, answer_sentence, followup.
    """
    t = (q or "").lower()
    m = None

    # Fingers on a hand: one hand = 5, two hands = 10. Checked first so a
    # multi-sentence fallback ("So 2 + 1 is 3. How many fingers...?") does
    # not answer the arithmetic in the earlier sentence instead.
    if "finger" in t:
        if "two hands" in t or "both hands" in t:
            return {"kind": "fingers", "value": Decimal(10), "value_str": "10",
                    "problem": "fingers on two hands",
                    "working": "Count them: 5 on one hand and 5 on the other — 5 + 5 = 10.",
                    "answer_sentence": "You have 10 fingers on two hands.",
                    "followup": "Now you try: how many fingers do you have on one hand?"}
        return {"kind": "fingers", "value": Decimal(5), "value_str": "5",
                "problem": "fingers on one hand",
                "working": "Count them: thumb, pointer, middle, ring, pinky — that is 5.",
                "answer_sentence": "You have 5 fingers on one hand.",
                "followup": "Now you try: how many fingers do you have on two hands?"}

    # Seasons: "what season comes after X" / "before X". Checked early
    # (the word "season" never collides with arithmetic).
    m = re.search(r"season comes after\s+(summer|fall|autumn|winter|spring)", t)
    if m:
        x = _norm_season(m.group(1))
        y = _SEASONS[(_SEASONS.index(x) + 1) % 4]
        return {"kind": "season", "value": y, "value_str": y,
                "problem": "season after %s" % x,
                "working": "The seasons go in order: winter, spring, summer, fall, then winter again. After %s comes %s." % (x, y),
                "answer_sentence": "The season after %s is %s." % (x, y),
                "followup": "Now you try: what season comes after %s?" % y}
    m = re.search(r"season comes before\s+(summer|fall|autumn|winter|spring)", t)
    if m:
        x = _norm_season(m.group(1))
        y = _SEASONS[(_SEASONS.index(x) - 1) % 4]
        return {"kind": "season", "value": y, "value_str": y,
                "problem": "season before %s" % x,
                "working": "The seasons go in order: winter, spring, summer, fall, then winter again. Before %s comes %s." % (x, y),
                "answer_sentence": "The season before %s is %s." % (x, y),
                "followup": "Now you try: what season comes before %s?" % y}

    # A rectangle L long and W wide -> area L*W
    m = re.search(r"rectangle.*?(\d+)\s*(?:long|by).*?(\d+)\s*wide", t)
    if m:
        L, W = int(m.group(1)), int(m.group(2))
        v = L * W
        return {"kind": "area", "value": Decimal(v), "value_str": str(v),
                "problem": "%d x %d" % (L, W),
                "working": "Area is length times width: %d x %d = %d square units." % (L, W, v),
                "answer_sentence": "The area is %d square units." % v,
                "followup": "Now you try: a rectangle is 4 long and 3 wide. What is its area?"}

    # Train leaves at H:MM, arrives at H:MM -> elapsed time
    m = re.search(r"leaves? at\s*(\d+):(\d+).*?arrives? at\s*(\d+):(\d+)", t)
    if m:
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        mins = (h2 * 60 + m2) - (h1 * 60 + m1)
        h, r = divmod(mins, 60)
        if h and r:
            vs = "%d hour%s %d minutes" % (h, "s" if h > 1 else "", r)
            work = ("From %d:%02d to %d:%02d is %d hour%s. Then %d minutes more to %d:%02d."
                    % (h1, m1, h2, m1, h, "s" if h > 1 else "", r, h2, m2))
        elif h:
            vs = "%d hour%s" % (h, "s" if h > 1 else "")
            work = "From %d:%02d to %d:%02d is %d hour%s." % (h1, m1, h2, m2, h, "s" if h > 1 else "")
        else:
            vs = "%d minutes" % r
            work = "From %d:%02d to %d:%02d is %d minutes." % (h1, m1, h2, m2, r)
        return {"kind": "elapsed", "value": Decimal(mins), "value_str": vs,
                "problem": "%d:%02d to %d:%02d" % (h1, m1, h2, m2),
                "working": work,
                "answer_sentence": "The trip takes %s." % vs,
                "followup": "Now you try: a train leaves at 1:15 and arrives at 2:45. How long is the trip?"}

    # Clock: big hand on B, little hand on L -> L o'clock
    m = re.search(r"big hand is on\s*(\d+).*?little hand is on\s*(\d+)", t)
    if m:
        big, little = int(m.group(1)), int(m.group(2))
        return {"kind": "clock", "value": Decimal(little), "value_str": "%d o'clock" % little,
                "problem": "big hand %d, little hand %d" % (big, little),
                "working": ("The little hand shows the hour and the big hand shows the minutes. "
                            "The big hand is on %d, so it is o'clock, and the little hand is on %d."
                            % (big, little)),
                "answer_sentence": "The time is %d o'clock." % little,
                "followup": "Now you try: the big hand is on 12 and the little hand is on 6. What time is it?"}

    # Pizza: eat E slices of T equal slices -> fraction E/T
    m = re.search(r"(?:eat|ate)\s*(\d+)\s*slices?.*?(\d+)\s*equal slices", t)
    if m:
        e, tot = int(m.group(1)), int(m.group(2))
        fr = Fraction(e, tot)
        return {"kind": "pizza", "value": fr, "value_str": _fmt_frac(fr),
                "problem": "%d of %d slices" % (e, tot),
                "working": "%d out of %d slices is %s of the pizza." % (e, tot, _fmt_frac(fr)),
                "answer_sentence": "You ate %s of the pizza." % _fmt_frac(fr),
                "followup": "Now you try: you eat 3 slices of a pizza cut into 8 equal slices. What fraction did you eat?"}

    # Fraction addition: a/b + c/d (digits or words: "one half plus one quarter")
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*\+\s*(\d+)\s*/\s*(\d+)", t)
    if not m:
        m = re.search(r"((?:one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:half|halves|quarter|quarters|third|thirds|fourth|fourths|fifth|fifths|sixth|sixths|eighth|eighths))\s*(?:\+|plus)\s*((?:one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:half|halves|quarter|quarters|third|thirds|fourth|fourths|fifth|fifths|sixth|sixths|eighth|eighths))", t)
        if m:
            f1, f2 = _word_frac(m.group(1)), _word_frac(m.group(2))
            if f1 is not None and f2 is not None:
                return _frac_add_result(f1, f2)
    if m:
        a, b, c, d = (int(x) for x in m.groups())
        return _frac_add_result(Fraction(a, b), Fraction(c, d))

    # Money: costs C cents, pay with P cents -> change P - C
    # (either order: "costs 25, pay with 50" or "pay with 75, costs 30")
    m = re.search(r"costs?\s*(\d+)\s*cents?.*?pay with\s*(\d+)", t)
    if not m:
        m = re.search(r"pay with\s*(\d+).*?costs?\s*(\d+)", t)
        if m:
            p, c = int(m.group(1)), int(m.group(2))
            m = None  # reuse the block below with (c, p) order
            v = p - c
            return {"kind": "money", "value": Decimal(v), "value_str": str(v),
                    "problem": "%d - %d" % (p, c),
                    "working": "%d - %d = %d cents." % (p, c, v),
                    "answer_sentence": "You get %d cents in change." % v,
                    "followup": "Now you try: a pencil costs 25 cents. You pay with 75 cents. How much change do you get?"}
    if m:
        c, p = int(m.group(1)), int(m.group(2))
        v = p - c
        return {"kind": "money", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (p, c),
                "working": "%d - %d = %d cents." % (p, c, v),
                "answer_sentence": "You get %d cents in change." % v,
                "followup": "Now you try: a pencil costs 25 cents. You pay with 75 cents. How much change do you get?"}

    # Pizza: "eat N slices out of T" -> N/T
    m = re.search(r"(?:eat|ate)\s*(\d+)\s*slices?\s*out of\s*(\d+)", t)
    if m:
        e, tot = int(m.group(1)), int(m.group(2))
        fr = Fraction(e, tot)
        return {"kind": "pizza", "value": fr, "value_str": _fmt_frac(fr),
                "problem": "%d of %d slices" % (e, tot),
                "working": "%d out of %d slices is %s of the pizza." % (e, tot, _fmt_frac(fr)),
                "answer_sentence": "You ate %s of the pizza." % _fmt_frac(fr),
                "followup": "Now you try: you eat 3 slices of a pizza cut into 8 equal slices. What fraction did you eat?"}

    # "which number is bigger, A or B" -> max; "...smaller..." -> min
    m = re.search(r"which .*?bigger,?\s*(\d+)\s*(?:or|,)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        big, small = max(a, b), min(a, b)
        nums = ", ".join(str(x) for x in range(small, big + 1))
        return {"kind": "bigger", "value": Decimal(big), "value_str": str(big),
                "problem": "bigger of %d, %d" % (a, b),
                "working": "Count up from %d: %s — %d is bigger." % (small, nums, big),
                "answer_sentence": "%d is bigger than %d." % (big, small),
                "followup": "Now you try: which number is bigger, %d or %d?" % (big, big + 2)}
    m = re.search(r"which .*?smaller,?\s*(\d+)\s*(?:or|,)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        big, small = max(a, b), min(a, b)
        return {"kind": "smaller", "value": Decimal(small), "value_str": str(small),
                "problem": "smaller of %d, %d" % (a, b),
                "working": "%d is smaller than %d." % (small, big),
                "answer_sentence": "%d is smaller than %d." % (small, big),
                "followup": "Now you try: which number is smaller, %d or %d?" % (small, big)}

    # Word problems (K-4 phrasing — Run 2: Eirene answered "3 pencils + 2"
    # to a "3 apples, get 1 more" question and the layer had no pattern).
    # "have A ... get B more" -> A + B
    m = re.search(r"have\s*(\d+).*?get[s]?\s*(\d+)\s*more", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a + b
        work = ("Count on from %d: %s. So %d + %d = %d." % (a, _count_on(a, b), a, b, v)
                if b <= 10 else "%d + %d = %d." % (a, b, v))
        return {"kind": "add", "value": Decimal(v), "value_str": str(v),
                "problem": "%d + %d" % (a, b), "working": work,
                "answer_sentence": "%d + %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d apples. You get %d more. How many apples do you have now?" % (a + 1, b)}
    # "have A ... add B more" -> A + B
    m = re.search(r"have\s*(\d+).*?add\s*(\d+)\s*more", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a + b
        work = ("Count on from %d: %s. So %d + %d = %d." % (a, _count_on(a, b), a, b, v)
                if b <= 10 else "%d + %d = %d." % (a, b, v))
        return {"kind": "add", "value": Decimal(v), "value_str": str(v),
                "problem": "%d + %d" % (a, b), "working": work,
                "answer_sentence": "%d + %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d apples. You get %d more. How many do you have now?" % (a + 1, b)}
    # "A ... take away B" -> A - B
    m = re.search(r"(\d+).*?take[s]?\s*away\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a - b
        work = ("Count down from %d: %s. So %d - %d = %d." % (a, _count_down(a, b), a, b, v)
                if b <= 10 else "%d - %d = %d." % (a, b, v))
        return {"kind": "sub", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (a, b), "working": work,
                "answer_sentence": "%d - %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d pencils. You take away %d. How many are left?" % (a + 1, b)}
    # "A ... take B ... out" -> A - B ("take 2 pencils out")
    m = re.search(r"(\d+).*?take\s*(\d+).*?\bout\b", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a - b
        work = ("Count down from %d: %s. So %d - %d = %d." % (a, _count_down(a, b), a, b, v)
                if b <= 10 else "%d - %d = %d." % (a, b, v))
        return {"kind": "sub", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (a, b), "working": work,
                "answer_sentence": "%d - %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d pencils. You take %d out. How many are left?" % (a + 1, b)}
    # "what number comes after N" / "what comes after N" -> N + 1
    m = re.search(r"comes? after\s*(\d+)", t)
    if m:
        n = int(m.group(1))
        v = n + 1
        return {"kind": "after", "value": Decimal(v), "value_str": str(v),
                "problem": "%d + 1" % n,
                "working": "Count on from %d: %d. So the number after %d is %d." % (n, v, n, v),
                "answer_sentence": "The number after %d is %d." % (n, v),
                "followup": "Now you try: what number comes after %d?" % v}
    # "A ... give B to ..." -> A - B
    m = re.search(r"(\d+).*?give\s*(\d+)\s*to", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a - b
        work = ("Count down from %d: %s. So %d - %d = %d." % (a, _count_down(a, b), a, b, v)
                if b <= 10 else "%d - %d = %d." % (a, b, v))
        return {"kind": "sub", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (a, b), "working": work,
                "answer_sentence": "%d - %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d crayons. You give %d to a friend. How many are left?" % (a + 1, b)}

    # "N more than M" -> M + N
    m = re.search(r"(\d+(?:\.\d+)?)\s*more than\s*(\d+(?:\.\d+)?)", t)
    if m:
        n, base = _dec(m.group(1)), _dec(m.group(2))
        v = base + n
        return {"kind": "morethan", "value": v, "value_str": _fmt_dec(v),
                "problem": "%s + %s" % (_fmt_dec(base), _fmt_dec(n)),
                "working": "%s + %s = %s." % (_fmt_dec(base), _fmt_dec(n), _fmt_dec(v)),
                "answer_sentence": "%s more than %s is %s." % (_fmt_dec(n), _fmt_dec(base), _fmt_dec(v)),
                "followup": "Now you try: what is %s more than %s?" % (_fmt_dec(n), _fmt_dec(base + 1))}

    # "how many tens in N" -> N // 10
    m = re.search(r"how many tens (?:are )?in\s*(\d+)", t)
    if m:
        n = int(m.group(1))
        v = n // 10
        tens = ", ".join(str(10 * i) for i in range(1, v + 1))
        return {"kind": "tens", "value": Decimal(v), "value_str": str(v),
                "problem": "tens in %d" % n,
                "working": "Count by tens: %s — that is %d tens." % (tens, v),
                "answer_sentence": "There are %d tens in %d." % (v, n),
                "followup": "Now you try: how many tens are in %d?" % (n + 10)}

    # "half of N" -> N / 2
    m = re.search(r"half of\s*(\d+(?:\.\d+)?)", t)
    if m:
        n = _dec(m.group(1))
        v = n / 2
        return {"kind": "half", "value": v, "value_str": _fmt_dec(v),
                "problem": "half of %s" % _fmt_dec(n),
                "working": "Half means two equal parts. %s split into two equal parts is %s and %s." % (_fmt_dec(n), _fmt_dec(v), _fmt_dec(v)),
                "answer_sentence": "Half of %s is %s." % (_fmt_dec(n), _fmt_dec(v)),
                "followup": "Now you try: what is half of %s?" % _fmt_dec(n + 2)}

    # "G groups of P" -> G * P
    m = re.search(r"(\d+)\s*groups? of\s*(\d+)", t)
    if m:
        g, p = int(m.group(1)), int(m.group(2))
        v = g * p
        parts = " + ".join([str(p)] * g)
        return {"kind": "groups", "value": Decimal(v), "value_str": str(v),
                "problem": "%d x %d" % (g, p),
                "working": "%d groups of %d is %s = %d." % (g, p, parts, v),
                "answer_sentence": "There are %d in all." % v,
                "followup": "Now you try: there are %d groups of %d apples. How many apples in all?" % (g + 1, p)}

    # Plain arithmetic: a + b, a - b, a x b, a / b (words or symbols)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+|plus)\s*(\d+(?:\.\d+)?)", t)
    if m:
        a, b = _dec(m.group(1)), _dec(m.group(2))
        v = a + b
        if a == a.to_integral_value() and b == b.to_integral_value() and b <= 10 and a <= 100:
            work = "Count on from %s: %s. So %s + %s = %s." % (_fmt_dec(a), _count_on(int(a), int(b)), _fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        elif a == a.to_integral_value() and b == b.to_integral_value():
            at, ao, bt, bo = int(a) // 10 * 10, int(a) % 10, int(b) // 10 * 10, int(b) % 10
            work = ("Add the tens first: %d + %d = %d. Then the ones: %d + %d = %d. "
                    "%d + %d = %s." % (at, bt, at + bt, ao, bo, ao + bo, at + bt, ao + bo, _fmt_dec(v)))
        else:
            work = "%s + %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        return {"kind": "add", "value": v, "value_str": _fmt_dec(v),
                "problem": "%s + %s" % (_fmt_dec(a), _fmt_dec(b)),
                "working": work,
                "answer_sentence": "%s + %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v)),
                "followup": "Now you try: what is %s + %s?" % (_fmt_dec(a + 1), _fmt_dec(b))}
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|minus)\s*(\d+(?:\.\d+)?)", t)
    if m:
        a, b = _dec(m.group(1)), _dec(m.group(2))
        v = a - b
        if a == a.to_integral_value() and b == b.to_integral_value() and b <= 10:
            work = "Count down from %s: %s. So %s - %s = %s." % (_fmt_dec(a), _count_down(int(a), int(b)), _fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        elif a == a.to_integral_value() and b == b.to_integral_value():
            bt = int(b) // 10 * 10
            work = ("Take away the tens first: %s - %d = %s. Then take away %d more: %s - %d = %s."
                    % (_fmt_dec(a), bt, _fmt_dec(a - bt), int(b) % 10, _fmt_dec(a - bt), int(b) % 10, _fmt_dec(v)))
        else:
            work = "%s - %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        return {"kind": "sub", "value": v, "value_str": _fmt_dec(v),
                "problem": "%s - %s" % (_fmt_dec(a), _fmt_dec(b)),
                "working": work,
                "answer_sentence": "%s - %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v)),
                "followup": "Now you try: what is %s - %s?" % (_fmt_dec(a + 1), _fmt_dec(b))}
    m = re.search(r"(\d+)\s*(?:x|times|\*|×)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a * b
        if a <= 10 and b <= 10:
            parts = " + ".join([str(b)] * a)
            work = "%d groups of %d is %s = %d." % (a, b, parts, v)
        else:
            at, ao = a // 10 * 10, a % 10
            work = "%d x %d is %d x %d = %d, plus %d x %d = %d. %d + %d = %d." % (a, b, at, b, at * b, ao, b, ao * b, at * b, ao * b, v)
        return {"kind": "mul", "value": Decimal(v), "value_str": str(v),
                "problem": "%d x %d" % (a, b),
                "working": work,
                "answer_sentence": "%d x %d = %d." % (a, b, v),
                "followup": "Now you try: what is %d times %d?" % (a, b + 1)}
    m = re.search(r"(\d+)\s*(?:÷|divided by|/)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if a % b:
            return None
        v = a // b
        counts = ", ".join(str(b * i) for i in range(1, v + 1))
        work = "How many %ds make %d? %s — that is %d groups. So %d ÷ %d = %d." % (b, a, counts, v, a, b, v)
        return {"kind": "div", "value": Decimal(v), "value_str": str(v),
                "problem": "%d ÷ %d" % (a, b),
                "working": work,
                "answer_sentence": "%d ÷ %d = %d." % (a, b, v),
                "followup": "Now you try: what is %d divided by %d?" % (a + b, b)}
    return None


# One-line explanations + follow-ups for the non-math K-4 questions.
# Used only when Eirene's reply is a bare answer with no teaching.
# 4th element: a word that, if already in her reply, means the explanation
# is already there — do not prepend a duplicate (Run 2 Q1 doubled the
# finger-counting because her reply already had it).
TEACHING_MAP = [
    ("finger", "Let's count them: thumb, pointer, middle, ring, pinky — that is 5 fingers on one hand.",
     "Now you try: how many fingers do you have on two hands?", "thumb"),
    ("bigger", "Count up from the smaller number to the bigger one. From 4: 5, 6, 7, 8, 9 — 9 is bigger.",
     "Now you try: which number is bigger, 3 or 7?", "count"),
    ("mia's bike", "The story says: 'Mia has a red bike.'",
     "Now you try: what does Mia like to watch?", "red"),
    ("where does mia", "The story says: 'Every morning she rides it to the park.'",
     "Now you try: what does Mia see at the park?", "park"),
    ("animals", "The story says: 'At the park she sees ducks in the pond.'",
     "Now you try: what do the ducks do in the pond?", "ducks"),
    ("season", "The seasons go spring, summer, fall, winter — fall comes after summer.",
     "Now you try: what season comes after fall?", "fall"),
    ("plants need", "Plants need water and sunlight to grow. Water helps them drink, and sunlight helps them make food.",
     "Now you try: name one more thing plants need to grow.", "sunlight"),
    ("ice", "Ice is frozen water. It keeps its shape, so it is a solid.",
     "Now you try: what happens to ice when it gets warm?", "solid"),
    ("bees make", "Bees make honey in their hive.",
     "Now you try: where do bees live?", "honey"),
]

_NEG_VERDICT = ["but wait", "not quite", "that's wrong", "that is wrong",
                "that's not right", "that is not right", "incorrect",
                "mistake", "you're wrong", "you are wrong",
                "let's try again", "not quite right", "might be wrong",
                "could be wrong", "that's not it", "that is not it",
                "good try", "you're close", "you are close", "so close",
                "you're almost", "you are almost"]
# NOTE: "good try" is consolation for a wrong answer — it IS a negative
# verdict ("Good try — the answer is X, not Y").
# NOTE: bare "mistake" (not just "made a mistake") — Run 2 caught Eirene
# saying "I think there might be a mistake!" to a CORRECT student answer
# (5 for 3+2). Hedged verdicts are still verdicts.
# NOTE: "the correct answer is" is deliberately NOT a negative-verdict
# phrase — Eirene says it in correct verdicts too ("So, the correct
# answer is 4. Well done!"). Treating it as negative caused false fixes.
_POS_VERDICT = ["you're right", "you are right", "you're correct",
                "you are correct", "that's right", "that is right",
                "absolutely right", "well done", "great job"]


def _verdict(reply):
    low = (reply or "").lower()
    if any(p in low for p in _NEG_VERDICT):
        return "neg"
    if any(p in low for p in _POS_VERDICT):
        return "pos"
    return None


def _num_equal(a, b):
    """Plain Decimal/Fraction equality (unlike _values_equal, takes two
    values, not a value and a comp dict). Season names compare as
    normalized strings (autumn == fall)."""
    if a is None or b is None:
        return None
    if isinstance(a, str) or isinstance(b, str):
        if not (isinstance(a, str) and isinstance(b, str)):
            return False
        return _norm_season(a) == _norm_season(b)
    if isinstance(a, Fraction) and isinstance(b, Fraction):
        return a == b
    try:
        fa = Fraction(a) if isinstance(a, Fraction) else Decimal(a)
        fb = Fraction(b) if isinstance(b, Fraction) else Decimal(b)
        if isinstance(fa, Fraction) or isinstance(fb, Fraction):
            return Fraction(fa) == Fraction(fb)
        return fa == fb
    except Exception:
        return False


def _verdict2(answer, comp, student_num):
    """Verdict for a follow-up reply: explicit phrases first; otherwise
    judge by the answer she states — if it matches the student's number
    she is agreeing with them, if it differs she is disagreeing.
    (Catches 'So 12 - 8 is 5, not 4' style verdicts, which carry no
    'wrong/close/mistake' wording at all.)"""
    v = _verdict(answer)
    if v is not None:
        return v
    stated = _stated_answer(answer, comp)
    if stated is None:
        return None
    if _num_equal(stated, student_num) is True:
        return "pos"
    return "neg"


def _answer_part(reply):
    """Eirene's reply minus a trailing follow-up question, so the numbers
    in the follow-up (e.g. 'what is 8 + 4?') are never mistaken for the
    answer she just gave."""
    text = (reply or "").strip()
    if not text.endswith("?"):
        return text
    # Drop the trailing question sentence (the follow-up). Boundaries are
    # ". ", "! " or "? " — splitting only on ". " lost the answer when a
    # statement ended in "!" ("...the hour is 12! Now you try: ...?").
    sents = _split_sentences(text)
    if len(sents) <= 1:
        return ""
    return " ".join(sents[:-1])


def _stated_answer(reply, comp):
    """The number Eirene states as her answer, from the part of her reply
    before any follow-up question. Returns Decimal/Fraction/str or None."""
    head = _answer_part(reply)
    # Cut at "but you said ..." — everything after it QUOTES THE STUDENT's
    # answer ("the answer is 1 hour 15 minutes, but you said 1 hour 30
    # minutes"): her stated answer is 1h15m, not the quoted 1h30m. Without
    # this cut the last-number/last-duration read picks up the student's
    # number and the layer thinks she agreed with them.
    head = re.split(r"\bbut you said\b|\byou answered\b|\byou wrote\b",
                    head, flags=re.IGNORECASE)[0]
    kind = comp["kind"] if comp else None
    if kind == "season":
        # Her asserted answer wins ("the correct answer is spring" beats
        # the "winter comes after fall" she affirmed just before it —
        # attempt 10 S-30 follow-up). Then "after X comes Y". Otherwise
        # do NOT guess: a reply that lists the whole order ("1. Summer,
        # 2. Autumn, 3. Winter, 4. Spring") would misread as its last
        # season, so return None and leave it unjudged.
        am = re.findall(r"(?:correct answer is|answer is)\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if am:
            return _norm_season(am[-1])
        m = re.search(r"after\s+(winter|spring|summer|fall|autumn)\s+comes\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if m:
            return _norm_season(m.group(2))
        m = re.search(r"comes after\s+(winter|spring|summer|fall|autumn)\s+is\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if m:
            return _norm_season(m.group(2))
        m = re.search(r"after\s+(winter|spring|summer|fall|autumn)\s+is\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if m:
            return _norm_season(m.group(2))
        return None
    if kind == "elapsed":
        # Take the LAST duration in the reply — the working mentions
        # intermediate durations ("From 1:15 to 2:15 is 1 hour") before
        # the final answer ("the answer is 1 hour 30 minutes").
        d = _parse_duration(head)
        return d
    if kind in ("pizza", "fracadd"):
        frs = re.findall(r"\d+/\d+", head)
        if frs:
            try:
                return Fraction(frs[-1])
            except Exception:
                pass
        # Word fractions: "two eighths", "a quarter", "one half".
        wf = re.findall(r"(?:one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:half|halves|quarter|quarters|third|thirds|fourth|fourths|fifth|fifths|sixth|sixths|eighth|eighths)", head)
        if wf:
            fr = _word_frac(wf[-1])
            if fr is not None:
                return fr
        if "quarter" in head or "one-fourth" in head:
            return Fraction(1, 4)
        if "half" in head:
            return Fraction(1, 2)
        return None
    if kind == "clock":
        # Prefer her ASSERTED answer ("the time is 6 o'clock") — take the
        # last assertion, since the working may discuss an earlier clock
        # first. Otherwise take the LAST "N o'clock" mention: the working
        # names hand positions first ("the 9 o'clock mark") and her
        # concluded answer last. First-match was the bug: in the G1-10
        # follow-up she said "the time is 6 o'clock" (wrong) after
        # mentioning "the 9 o'clock mark", and first-match read 9 — the
        # student's correct answer — so the layer thought she agreed.
        am = re.findall(r"(?:time is|it is|answer is)\s+(\d+)\s*o'clock", head)
        if am:
            return Decimal(int(am[-1]))
        # "the hour is 12" with no "o'clock" at all — she names the hour
        # directly (attempt 8 G1-10: "the hour is 12!" for a 3 o'clock
        # question; no o'clock string anywhere, so the old code returned
        # None and could not judge). Last mention wins, as above.
        hm = re.findall(r"hour is\s+(\d+)", head)
        if hm:
            return Decimal(int(hm[-1]))
        ms = re.findall(r"(\d+)\s*o'clock", head)
        if ms:
            return Decimal(int(ms[-1]))
        # "the time is 6" with no o'clock and no "hour" after the number.
        tm = re.findall(r"time is\s+(\d+)(?!\s*hour)", head)
        if tm:
            return Decimal(int(tm[-1]))
        # "N minutes past the hour" states MINUTES, not an hour — it can
        # never equal an o'clock answer ("3 minutes past the hour" is
        # 12:03, not 3 o'clock; attempt 9 G1-10). "half past" / "quarter
        # past" are the same. Return the impossible hour to force a fix.
        # "0 minutes past" is exactly on the hour but states no hour, so
        # leave it unjudged (None) rather than forcing a fix.
        if re.search(r"half past|quarter past", head):
            return Decimal(-1)
        mm = re.findall(r"(\d+)\s*minutes?\s*past", head)
        if mm:
            if int(mm[-1]) == 0:
                return None
            return Decimal(-1)
        # Digital form: "12:03" means hour 12, minutes 3 — NOT 3 o'clock.
        # MM == 0 is a real o'clock answer; anything else can never equal
        # an o'clock value, so return an impossible hour to force a fix.
        # Last match — her concluded answer comes after any working times.
        dm = re.findall(r"(\d+):(\d+)", head)
        if dm:
            h, mn = int(dm[-1][0]), int(dm[-1][1])
            if mn == 0:
                return Decimal(h)
            return Decimal(-1)
        return None
    if kind in ("bigger", "smaller"):
        # The number she CLAIMS is bigger/smaller — "4 is bigger than 9"
        # states 4, even though 9 is the last number in the sentence.
        word = "bigger" if kind == "bigger" else "smaller"
        m = re.search(r"(\d+)\s+is\s+(?:the\s+)?" + word, head)
        if m:
            return Decimal(int(m.group(1)))
        m = re.search(r"(\d+)\s+is\s+(?:the\s+)?(?:biggest|smallest)", head)
        if m:
            return Decimal(int(m.group(1)))
        return None
    # Plain number: the last number before the follow-up question.
    # (Counts and workings come first; the stated answer comes last.)
    # EXCEPT the "is X, not Y" construction: "12 - 8 is 4, not 5" states 4,
    # but the last number is 5 — take the number before "not".
    m = re.search(r"(\d+(?:\.\d+)?)\s*,?\s*not\s+\d+", head)
    if m:
        d = _dec(m.group(1))
        if d is not None:
            return d
    nums = _numbers_in(head)
    if not nums:
        return None
    last = nums[-1]
    if isinstance(last, Fraction):
        return last
    return last


def _values_equal(stated, comp):
    if stated is None:
        return None  # could not tell
    v = comp["value"]
    if isinstance(v, str):
        # Season names (autumn == fall).
        if not isinstance(stated, str):
            return False
        return _norm_season(stated) == _norm_season(v)
    if isinstance(v, Fraction) and isinstance(stated, Fraction):
        return stated == v
    if isinstance(v, Fraction):
        try:
            return Decimal(stated.numerator) / Decimal(stated.denominator) == Decimal(v.numerator) / Decimal(v.denominator)
        except Exception:
            return False
    if isinstance(stated, Fraction):
        try:
            return Decimal(v) == Decimal(stated.numerator) / Decimal(stated.denominator)
        except Exception:
            return False
    try:
        return Decimal(stated) == Decimal(v)
    except Exception:
        return False


def _teaching_for(question):
    low = (question or "").lower()
    for key, expl, follow, already in TEACHING_MAP:
        if key in low:
            return expl, follow, already
    return None, "Now you try: tell me one thing you learned from this.", None


def verify_and_fix(messages, answer):
    """Check Eirene's reply; return (fixed_answer, was_fixed, reason).

    messages: the full history as sent to Ollama (last user message is the
    student's latest message). answer: Eirene's raw reply.
    """
    if not messages:
        return answer, False, ""
    # Last user message and the assistant message before it.
    last_user = ""
    prev_asst = ""
    for m in reversed(messages):
        if m.get("role") == "user" and not last_user:
            last_user = m.get("content", "")
        elif m.get("role") == "assistant" and last_user and not prev_asst:
            prev_asst = m.get("content", "")
            break
    if not last_user:
        return answer, False, ""

    low_user = last_user.strip().lower()
    is_bare_answer = ("?" not in low_user and len(low_user) < 40
                      and (_numbers_in(last_user) or _season_in(last_user)))

    # Case B: the student just answered Eirene's follow-up question.
    if is_bare_answer and "?" in (prev_asst or ""):
        # The question she actually asked is the LAST sentence (the one
        # ending in "?"). Earlier sentences may contain other numbers
        # ("10 more than 23 is actually 32") that must NOT be parsed as
        # the question — that mis-binding caused the Q8 wrong verdict.
        qpart = prev_asst.strip()
        if qpart.endswith("?"):
            qpart = qpart[:-1]
        qsents = _split_sentences(qpart)
        her_q = qsents[-1].strip() if qsents else qpart
        comp = compute_answer(her_q)
        if comp is None:
            # Fallback: the numbers may sit in the sentence BEFORE the
            # question sentence ("...the big hand is on 12 and the little
            # hand is on 6. What time is it?") — try the last two sentences.
            # Whole-text fallback is NOT used: earlier sentences hold other
            # numbers ("10 more than 23 is actually 32") that mis-bind.
            if len(qsents) >= 2:
                comp = compute_answer(" ".join(qsents[-2:]))
        student_num = _last_number(last_user)
        if comp is not None and comp.get("kind") == "elapsed":
            # "1 hour 30 minutes" is 90, not 30 (the last number).
            dur = _parse_duration(last_user)
            if dur is not None:
                student_num = dur
        if comp is not None and comp.get("kind") == "season":
            # "winter" has no number — read the season name itself.
            s = _season_in(last_user)
            if s is not None:
                student_num = s
        if comp is not None and student_num is not None:
            ok = _values_equal(student_num, comp)
            verdict = _verdict2(answer, comp, student_num)
            if ok is True and verdict == "pos":
                # A positive phrase ("You are correct...") cannot rescue a
                # reply whose STATED answer contradicts the student
                # ("...but the correct answer is spring" — attempt 10
                # S-30 follow-up). The stated answer is the operative
                # verdict. (Only when the student was right: when they
                # were wrong, a pos verdict is already fixed below.)
                stated = _stated_answer(answer, comp)
                if stated is not None and _num_equal(stated, student_num) is not True:
                    verdict = "neg"
            if ok is True and verdict == "neg":
                fixed = ("Let's check it together: %s You're right! Well done! %s"
                         % (comp["working"], comp["followup"]))
                return fixed, True, "wrong verdict fixed (student was right, Eirene said wrong)"
            if ok is False and verdict == "pos":
                stu = (student_num if isinstance(student_num, str)
                       else (_fmt_dec(student_num) if not isinstance(student_num, Fraction) else _fmt_frac(student_num)))
                fixed = ("Let's check it together: %s Good try — the answer is %s, not %s. %s"
                         % (comp["working"], comp["value_str"], stu,
                            comp["followup"]))
                return fixed, True, "wrong verdict fixed (student was wrong, Eirene said right)"
            if (ok is True and verdict == "pos") or (ok is False and verdict == "neg"):
                # Verdict is correct — leave the reply alone. (Without this,
                # a correct verdict with no "?" fell through to the generic
                # path and got a junk "tell me one thing you learned"
                # follow-up appended.)
                return answer, False, ""
        # No computable pattern or no verdict to judge: fall through to
        # teaching enforcement below.

    # Case A: the student asked a question; check Eirene's stated answer.
    comp = compute_answer(last_user)
    if comp is not None:
        stated = _stated_answer(answer, comp)
        eq = _values_equal(stated, comp)
        if eq is False:
            # The working already states the answer for most kinds
            # ("Count on from 7: 8, 9, 10, 11, 12. So 7 + 5 = 12.");
            # only restate it when the working does not contain the value
            # (elapsed time, clock) — and never with a stray "So, The".
            tail = comp["answer_sentence"] if comp["value_str"] not in comp["working"] else ""
            fixed = re.sub(r"\s+", " ", "Let's work it out together: %s %s %s"
                           % (comp["working"], tail, comp["followup"])).strip()
            return fixed, True, "wrong answer fixed (%s should be %s)" % (
                _fmt_dec(stated) if isinstance(stated, Decimal) else (stated if stated is not None else "?"),
                comp["value_str"])
        # Right answer but a bare restatement: prepend the working so the
        # student sees how, not just what.
        if len((answer or "").split()) < 30:
            fixed = "Let's work it out: %s %s" % (comp["working"], answer)
            answer = fixed
            # fall through to the follow-up check below
            was_fixed = True
            reason = "working added to short answer"
        else:
            was_fixed = False
            reason = ""
        if "?" not in answer:
            answer = answer.rstrip() + " " + comp["followup"]
            was_fixed = True
            reason = (reason + "; " if reason else "") + "follow-up question added"
        return answer, was_fixed, reason

    # Non-math question: bare answer gets its mapped explanation + follow-up.
    expl, follow, already = _teaching_for(last_user)
    words = len((answer or "").split())
    fixed = answer
    was_fixed = False
    reason = ""
    if expl and words < 30 and not (already and already in (answer or "").lower()):
        fixed = expl + " " + answer
        was_fixed = True
        reason = "explanation added to bare answer"
    if "?" not in fixed:
        fixed = fixed.rstrip() + " " + follow
        was_fixed = True
        reason = (reason + "; " if reason else "") + "follow-up question added"
    return fixed, was_fixed, reason
