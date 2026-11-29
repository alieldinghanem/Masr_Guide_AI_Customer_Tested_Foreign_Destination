"""Masr Guide's conversational itinerary orchestrator.

Turns natural language into a *validated* planning request; never asks the LLM to
invent stops or route timings. An optional Gemini extraction enhances phrasing;
local deterministic rules always work without internet or paid services.

MVP scope: illustrative attractions, capped at 30 days and curated cities. Travel
between phase boundaries is approximate and is displayed separately, NOT used
as a guarantee of feasibility or realtime logistics.
"""
import json
import re
from copy import deepcopy
from typing import Any
from fastapi import HTTPException

from .conversation_router import detect_language, is_place_information_request
from .catalog_extra import CITY_AR
from .database import all_places
from .gemini_client import gemini_key, generate
from .openai_client import openai_key, generate as generate_openai
import os
from .guide import answer_chat
from .planner import build_plan, city_centres, estimate_transfer
from .schemas import PlanRequest, TripState
from .trip_constraints import required_places, swimming_days, late_arrival, rest_only

_CITY_ALIASES = {
    'cairo': 'Cairo', 'القاهره': 'Cairo', 'القاهرة': 'Cairo', 'للقاهرة': 'Cairo',
    'giza': 'Giza', 'الجيزة': 'Giza', 'الجيزه': 'Giza',
    'luxor': 'Luxor', 'louxor': 'Luxor', 'الأقصر': 'Luxor', 'الاقصر': 'Luxor',
    'للأقصر': 'Luxor', 'للاقصر': 'Luxor',
    'le caire': 'Cairo', 'caire': 'Cairo', 'assouan': 'Aswan', 'alexandrie': 'Alexandria',
    'aswan': 'Aswan', 'اسوان': 'Aswan', 'أسوان': 'Aswan',
    'alexandria': 'Alexandria', 'الاسكندرية': 'Alexandria', 'الإسكندرية': 'Alexandria',
    'للاسكندرية': 'Alexandria', 'للإسكندرية': 'Alexandria', 'اسكندريه': 'Alexandria',
    'hurghada': 'Hurghada', 'الغردقة': 'Hurghada', 'الغردقه': 'Hurghada', 'للغردقة': 'Hurghada', 'للغردقه': 'Hurghada',
    'sharm el sheikh': 'Sharm El Sheikh', 'sharm': 'Sharm El Sheikh', 'شرم الشيخ': 'Sharm El Sheikh',
    'dahab': 'Dahab', 'دهب': 'Dahab', 'دهب ': 'Dahab',
    'siwa': 'Siwa', 'سيوة': 'Siwa', 'سيوه': 'Siwa',
    'fayoum': 'Fayoum', 'الفيوم': 'Fayoum',
    'abu simbel': 'Abu Simbel', 'أبو سمبل': 'Abu Simbel',
    'saint catherine': 'Saint Catherine', 'سانت كاترين': 'Saint Catherine',
    'marsa matrouh': 'Marsa Matrouh', 'مرسى مطروح': 'Marsa Matrouh',
}
# Explicit destinations outside our Egypt-only catalogue. These are checked
# BEFORE the generic Cairo fallback. Never silently replace a customer's
# requested non-Egyptian location with a different city.
_NON_EGYPT_DESTINATIONS = {
    'rome': 'Rome', 'roma': 'Rome', 'روما': 'Rome',
    'paris': 'Paris', 'باريس': 'Paris',
    'london': 'London', 'لندن': 'London',
    'dubai': 'Dubai', 'دبي': 'Dubai',
    'istanbul': 'Istanbul', 'اسطنبول': 'Istanbul', 'إسطنبول': 'Istanbul',
    'tokyo': 'Tokyo', 'طوكيو': 'Tokyo',
    'barcelona': 'Barcelona', 'برشلونة': 'Barcelona',
    'madrid': 'Madrid', 'مدريد': 'Madrid',
    'berlin': 'Berlin', 'برلين': 'Berlin',
    'riyadh': 'Riyadh', 'الرياض': 'Riyadh',
    'jeddah': 'Jeddah', 'جدة': 'Jeddah',
    'mecca': 'Mecca', 'مكة': 'Mecca',
    'saudi arabia': 'Saudi Arabia', 'السعودية': 'Saudi Arabia',
    'turkey': 'Turkey', 'تركيا': 'Turkey',
    'italy': 'Italy', 'إيطاليا': 'Italy', 'ايطاليا': 'Italy',
    'france': 'France', 'فرنسا': 'France',
}


def _explicit_non_egypt_destination(message: str) -> list[str]:
    text = message.lower()
    return sorted({name for alias, name in _NON_EGYPT_DESTINATIONS.items()
                   if re.search(r'(?<!\w)(?:و)?(?:ل)?' + re.escape(alias) + r'(?!\w)', text)})


_BEACH = ('beach', 'sea', 'red sea', 'coast', 'snorkel', 'diving', 'بحر', 'شاطئ', 'شواطئ', 'غوص', 'سباحة', 'mer', 'plage', 'hurghada', 'الغردقة', 'الغردقه', 'للغردقة', 'للغردقه', 'sharm', 'شرم الشيخ', 'dahab', 'دهب')
_HISTORY = ('history', 'historic', 'ancient', 'museum', 'pyramid', 'temple', 'ruins', 'heritage', 'آثار', 'اثار', 'تاريخ', 'معابد', 'متحف', 'اهرام', 'histoire', 'antique')
_PLAN = ('plan', 'itinerary', 'trip', 'holiday', 'travel', 'visit egypt', 'week', 'days', 'route', 'برنامج', 'رحلة', 'اسبوع', 'أسبوع', 'يوم', 'زيارة', 'visiter', 'voyage', 'jours', 'semaine')
_EDIT = ('move ', 'transfer ', 'shift ', 'انقل', 'نقل ', 'حوّل', 'حول ', 'change', 'replace', 'instead', 'remove', 'swap', 'modify', 'add one', 'extra day', 'more day', 'switch', 'غير', 'غيّر', 'بدل', 'بدّل', 'استبدل', 'خلي', 'خلّي', 'خلينا', 'احذف', 'شيل', 'زود', 'زيادة', 'ضيف', 'plus de', 'remplace', 'add ', 'include ', 'أضف', 'اضف', 'more days', 'fewer days', 'less days', 'مدة الرحلة', 'المدة', 'ميزانيتي', 'budget', 'معايا')


def mentioned_cities(text: str, available: set[str]) -> list[str]:
    t = text.lower()
    matches = [(t.index(alias), -len(alias), canonical)
               for alias, canonical in _CITY_ALIASES.items()
               if canonical in available and alias in t]
    return list(dict.fromkeys(city for _, _, city in sorted(matches)))



def _explicit_city_allocations(message: str, available: set[str]) -> list[tuple[str, int]]:
    """Parse clearly expressed per-city durations, including Arabic 'يومين'.

    Do not infer allocations when any named destination lacks a duration.
    A structured state rather than an LLM decides the authoritative day count.
    """
    t = _digits(message)
    unit = r'(?:days?|jours?|أيام|ايام|يوم|ليالي|ليلة|nights?)'
    amount = r'(?:\d{1,2}|يومين|يومان|one|two|three|four|five|six|seven|eight|nine|ten|un|deux|trois|quatre|cinq|six|sept|huit|neuf|dix)'
    prep = r'(?:in|at|for|on|في|على|علي|ل|لل|ب|الى|إلى)'
    results = {}
    for alias, city in sorted(_CITY_ALIASES.items(), key=lambda item: -len(item[0])):
        if city not in available:
            continue
        name = re.escape(alias.strip())
        patterns = (
            rf'(?<![\w])(?:و\s*)?({amount})\s*(?:{unit}\s*)?(?:{prep}\s*){{0,2}}{name}(?!\w)',
            rf'(?<!\w){name}\s*(?:{prep}\s*){{0,2}}({amount})\s*(?:{unit})?',
        )
        for pattern in patterns:
            found = re.search(pattern, t)
            if not found:
                continue
            value = found.group(1)
            count = {'يومين': 2, 'يومان': 2, 'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'un': 1, 'deux': 2, 'trois': 3, 'quatre': 4, 'cinq': 5, 'six': 6, 'sept': 7, 'huit': 8, 'neuf': 9, 'dix': 10}.get(value)
            if count is None:
                count = int(value)
            if 1 <= count <= 30 and (city not in results or found.start() < results[city][0]):
                results[city] = (found.start(), count)
    named = mentioned_cities(message, available)
    if len(named) < 2 or any(city not in results for city in named):
        return []
    return [(city, count) for city, (_, count) in sorted(results.items(), key=lambda item: item[1][0])]


def _full_reallocation(state: dict, message: str, available: set[str]) -> dict | None:
    """Treat a COMPLETE, explicitly requested city/day split as a new version of
    the plan. The requested destinations replace the prior split, never a
    guessed mutation of unrelated phases. Preserve user preferences.
    """
    phrase = _digits(message)
    if not re.search(
        r'(?:غير(?:ها|ه|لي|الرحلة| البرنامج)?|غيّر|خلي(?:ها|ه| الرحلة)?|'
        r'اعد(?:ها| تخطيط)|أعد(?:ها| تخطيط)|وزع|وزّع|'
        r'change (?:it|the trip|my trip|the itinerary)|replan|'
        r'make (?:it|the trip|my trip)|set (?:it|the trip)|répartis|modifie)', phrase
    ):
        return None
    allocation = _explicit_city_allocations(message, available)
    if not allocation or len(allocation) > 5:
        return None
    days = sum(count for _, count in allocation)
    declared = _declared_overall_duration(message)
    if days > 30 or (declared is not None and declared != days):
        return None
    rebuilt = _standard_state(
        days, any(p['kind'] == 'history' for p in state['phases']),
        any(city in {'Hurghada', 'Sharm El Sheikh', 'Dahab', 'Alexandria'} for city, _ in allocation),
        [city for city, _ in allocation], message,
        state.get('budget_egp'), allocation
    )
    rebuilt['budget_usd'] = _budget_usd(message) or state.get('budget_usd')
    rebuilt['family'] = state['family']
    rebuilt['pace'] = state['pace']
    rebuilt['accessibility_needs'] = state.get('accessibility_needs', False)
    rebuilt['lighter_cities'] = [city for city in state.get('lighter_cities', [])
                                 if city in {name for phase in rebuilt['phases'] for name in phase['cities']}]
    return rebuilt


def _declared_overall_duration(message: str) -> int | None:
    """Separate a stated total from the individual city-day amounts."""
    t = _digits(message)
    match = re.search(
        r'(?:\b(?:plan|trip|journey|holiday)\b|رحلة|برنامج|مدة الرحلة)'
        r'[^\d]{0,24}(\d{1,2})\s*(?:days?|jours?|يوم|أيام|ايام)', t)
    if not match:
        return None
    # 'Plan 10 days in Cairo' declares a *city stay*, not a 10-day total.
    suffix = t[match.end():]
    # 'Change the trip: 3 days Cairo and 3 days Aswan' is a complete
    # city-by-city allocation, NOT a declaration that the whole trip lasts
    # three days. A destination may immediately follow the unit, with or
    # without 'in'. Only a clearly separate total may override the sum.
    near = re.match(r'\s*(?:(?:in|at|for|في|على|علي)\s+)?(.+)', suffix)
    if near:
        for alias in _CITY_ALIASES:
            if re.match(re.escape(alias.strip()) + r'(?!\w)', near.group(1)):
                return None
    return int(match.group(1))


def _digits(text: str) -> str:
    """Normalize Arabic and Eastern-Arabic numerals before intent extraction."""
    return text.lower().translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789'))


def _explicit_phase_days(message: str, segment: str) -> int | None:
    """Recognize explicit regional splits without guessing from unrelated numbers.

    Examples: '7 أيام على البحر', '7 البحر', '13 يوم في القاهرة',
    '7 days by the sea', 'Hurghada 7 days'. The number must be adjacent to
    the location, allowing only a unit and common prepositions in between.
    """
    t = _digits(message)
    beach_terms = r'(?:البحر|بحر|الشاطئ|شاطئ|شواطئ|beach|sea|seaside|للغردقة|للغردقه|الغردقة|الغردقه|hurghada|شرم الشيخ|sharm(?: el sheikh)?)'
    culture_terms = r'(?:القاهرة|القاهره|cairo|الأقصر|الاقصر|luxor|أسوان|اسوان|aswan|الجيزة|الجيزه|giza)'
    place = beach_terms if segment == 'beach' else culture_terms
    unit = r'(?:يوم|أيام|ايام|days?|jours?)'
    preposition = r'(?:في|على|علي|ع|ل|لل|ب|at|in|on|by|for|the|of|to|around)'
    forward = rf'(?<!\d)(\d{{1,2}})\s*(?:{unit}\s*)?(?:{preposition}\s*){{0,3}}{place}'
    reverse = rf'{place}\s*(?:{preposition}\s*){{0,2}}(\d{{1,2}})\s*(?:{unit})?'
    for regex in (forward, reverse):
        found = re.search(regex, t)
        if found:
            value = int(found.group(1))
            return value if 1 <= value <= 30 else None
    return None


def total_days(message: str) -> int | None:
    t = _digits(message)
    # Explicit total-trip duration wins over earlier per-city allocations, e.g.
    # "7 days on the beach, but change the whole trip to 20 days".
    overall = re.search(
        r'(?:whole\s+trip|entire\s+trip|total\s+(?:trip\s+)?duration|'
        r'الرحلة\s*(?:كلها|كاملة|بكاملها)?|مدة\s+الرحلة)'
        r'[^\d]{0,28}(\d{1,3})\s*(?:days?|jours?|يوم|أيام|ايام)', t)
    if overall:
        return int(overall.group(1))
    # Accept adjectival English durations such as "a 14-day family trip" as
    # well as the conventional "14 days" form.
    dates = [int(m.group(1)) for m in re.finditer(
        r'(?<!\d)(\d{1,3})\s*(?:-\s*)?(?:days?|jours?|يوم|أيام|ايام)', t)]
    if not dates:
        word_numbers = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
                        'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10,
                        'un': 1, 'deux': 2, 'trois': 3, 'quatre': 4, 'cinq': 5,
                        'sept': 7, 'huit': 8, 'neuf': 9, 'dix': 10,
                        'onze': 11, 'douze': 12, 'quinze': 15, 'vingt': 20, 'trente': 30}
        word_durations = list(re.finditer(
            r'\b(' + '|'.join(word_numbers) + r')\s+(?:days?|jours?)\b', t))
        # If several city durations were named, never mistake the first for
        # the full holiday. A single duration can safely initialize a draft.
        if len(word_durations) == 1:
            return word_numbers[word_durations[0].group(1)]
    # '20 days: 13 days Cairo, 7 days beach' is a 20-day trip, not 13.
    if dates:
        if len(dates) > 2 and max(dates) == sum(dates) - max(dates):
            return max(dates)
        if len(dates) == 2:
            sea = _explicit_phase_days(t, 'beach')
            city = _explicit_phase_days(t, 'culture')
            if sea is not None and city is not None and sea + city <= 30:
                return sea + city
        return dates[0]
    for pattern, factor in [
        (r'\b(\d{1,2})\s*weeks?\b', 7),
        (r'(\d{1,2})\s*(?:اسابيع|أسابيع|اسبوع|أسبوع)', 7),
    ]:
        found = re.search(pattern, t)
        if found:
            return int(found.group(1)) * factor
    if any(word in t for word in ('one day', 'a day', 'يوم واحد', 'يوما واحدا', 'يومًا واحدًا', 'un jour')):
        return 1
    if any(word in t for word in ('two weeks', 'fortnight', 'اسبوعين', 'أسبوعين', 'deux semaines')):
        return 14
    if any(word in t for word in ('one week', 'a week', 'اسبوع واحد', 'أسبوع واحد', 'une semaine')):
        return 7
    # A bare week is also a valid answer to a duration question.
    if re.search(r'(?<![\w])(?:اسبوع|أسبوع)(?![\w])', t):
        return 7
    # Month-length intent for an *undated* trip: use an explicitly provisional
    # 30-day planning window. Never interpret 'next month' or a named calendar
    # month as 30 dates, because actual calendar lengths vary (28–31 days).
    month_count = re.search(
        r'(?<!\w)(\d{1,2})\s*(?:months?|أشهر|اشهر|شهور)(?!\w)', t)
    if month_count:
        return int(month_count.group(1)) * 30
    if re.search(r'(?<!\w)(?:one|a)\s+month(?!\w)|'
                 r'(?<!\w)(?:un|une)\s+mois(?!\w)|'
                 r'(?<!\w)شهر(?:\s+واحد|\s+كامل)?(?!\w)', t):
        return 30
    beach = _explicit_phase_days(t, 'beach')
    culture = _explicit_phase_days(t, 'culture')
    if beach is not None and culture is not None and beach + culture <= 30:
        return beach + culture
    return None


def _relative_trip_extension(message: str) -> int | None:
    """Return an explicitly requested increase to the total trip duration."""
    t = _digits(message)
    total_phrase = r'(?:إجمالي\s+(?:مدة\s+)?الرحلة|اجمالي\s+(?:مدة\s+)?الرحلة|مدة\s+الرحلة|الرحلة\s+كلها|whole\s+trip|entire\s+trip|total\s+(?:trip\s+)?duration)'
    additive = r'(?:زود|زيد|مدد|اضف|زيادة|extend|increase|add)'
    if not (re.search(total_phrase, t, flags=re.I) and re.search(additive, t, flags=re.I)):
        return None
    amount = re.search(
        r'(?:ب(?:مقدار)?\s*)?(\d{1,2})\s*(?:days?|يوم|أيام|ايام)', t, flags=re.I)
    if amount:
        return int(amount.group(1))
    if re.search(r'(?:يوم\s+واحد|one\s+(?:more\s+)?day|an?\s+extra\s+day)', t, flags=re.I):
        return 1
    if re.search(r'(?:يومين|يومان|two\s+(?:more\s+)?days)', t, flags=re.I):
        return 2
    # In Arabic, "زود إجمالي الرحلة يوم للإسكندرية" already states an
    # unambiguous one-day increase; "واحد" is optional in ordinary speech.
    if re.search(r'(?<!\w)يوم(?!\w)', t):
        return 1
    return None


def _extension_city_from_context(request, message: str, state: dict, available: set[str]) -> str | None:
    """Resolve the city for a clarified extension from literal chat context."""
    present = {city for phase in state['phases'] for city in phase['cities']}
    # Cities named after "without/من غير" are protected from the edit, not
    # candidates to receive the extra days. Never count them as targets.
    target_clause = re.split(r'\bwithout\b|\band\s+keep\b|من\s+غير|بدون|وخلي\s+(?:أيام\s+|ايام\s+)?(?=ال)',
                             message, maxsplit=1, flags=re.I)[0]
    current = [city for city in mentioned_cities(target_clause, available) if city in present]
    if len(current) == 1:
        return current[0]
    if len(current) > 1:
        return None
    for turn in reversed(request.history):
        if turn.role != 'user':
            continue
        prior = [city for city in mentioned_cities(turn.content, available) if city in present]
        if len(prior) == 1 and re.search(
                r'(?:\b(?:add|increase|extend)\b|زود|زيد|ضيف|اضف)',
                _digits(turn.content), flags=re.I):
            return prior[0]
    return None


def _apply_relative_extension(state: dict, amount: int, city: str | None) -> dict | None:
    """Extend without taking or redistributing any existing city days."""
    if amount < 1 or state['days'] + amount > 30 or city is None:
        return None
    matches = [i for i, phase in enumerate(state['phases']) if city in phase['cities']]
    if len(matches) != 1:
        return None
    index = matches[0]
    updated = deepcopy(state)
    phase = updated['phases'][index]
    if len(phase['cities']) > 1:
        # Freeze the planner's current per-city allocation before extending a
        # shared phase. Increasing its total directly could move another city's
        # days when the planner distributes the new total.
        if len(updated['phases']) - 1 + len(phase['cities']) > 5:
            return None
        current = build_plan(PlanRequest(
            cities=phase['cities'], days=phase['days'], interests=phase['interests'],
            pace=state['pace'], family=state['family'], optimize_route=False,
            language='en',
        ))['day_allocation']
        separate = []
        for name in phase['cities']:
            segment = deepcopy(phase)
            segment['cities'] = [name]
            segment['days'] = current[name]
            separate.append(segment)
        updated['phases'][index:index + 1] = separate
        index += phase['cities'].index(city)
    updated['days'] += amount
    updated['phases'][index]['days'] += amount
    return updated


_CITY_INCREASE_QUESTION = {
    'Arabic': ('لم أغيّر توزيع أيام رحلتك. هل تريد زيادة إجمالي مدة الرحلة، '
               'أم نقل الأيام من مدينة أخرى؟ اذكر المدينة التي سننقل منها الأيام.'),
    'English': ('Your trip is unchanged. Should I extend the whole trip, or transfer days '
                'from another city? For a transfer, please specify the source city.'),
}


def _pending_city_increase(history) -> tuple[int, str] | None:
    if len(history) < 2:
        return None
    previous, clarification = history[-2:]
    if (previous.role != 'user' or clarification.role != 'assistant'
            or clarification.content not in _CITY_INCREASE_QUESTION.values()):
        return None
    # Only recover an amount and destination literally stated in the previous
    # user turn. Full matches exclude negation, conditions, and mixed edits.
    prior = _digits(re.sub(r'[\u064b-\u065f\u0670]', '', previous.content)).strip(' .!؟?')
    english_counts = dict(zip(
        ('one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'),
        range(1, 11),
    ))
    english = re.fullmatch(
        r'(?:please\s+)?add\s+(?P<count>\d{1,2}|a|an|' + '|'.join(english_counts)
        + r')\s+(?:(?:more|extra)\s+)?days?\s+(?:to|in|for)\s+(?P<city>.+)', prior,
    )
    arabic = re.fullmatch(
        r'(?:زود|زيد|ضيف|أضف|اضف)\s+(?:(?P<count>\d{1,2})\s*(?:يوم|أيام|ايام)'
        r'|(?P<words>يومين|يومان|يوم(?:\s+واحد)?))\s+(?:في\s+|ل\s*)?(?P<city>.+)', prior,
    )
    if english:
        count = english['count']
        amount = int(count) if count.isdecimal() else english_counts.get(count, 1)
        return (amount, city) if (city := _CITY_ALIASES.get(english['city'])) else None
    if arabic:
        raw_city = arabic['city']
        city = _CITY_ALIASES.get(raw_city)
        if city is None and raw_city.startswith('ل'):
            city = _CITY_ALIASES.get('ال' + raw_city[1:])
        amount = 2 if arabic['words'] in ('يومين', 'يومان') else 1
        if arabic['count']:
            amount = int(arabic['count'])
        return (amount, city) if city else None
    return None


def _extended_trip_answer(amount: int, total: int, city: str, arabic: bool) -> str:
    if arabic:
        return (f'زودت إجمالي مدة الرحلة {amount} يوم إلى {total} أيام، '
                f'وضفت الزيادة إلى {CITY_AR.get(city, city)} من غير ما أقلل أيام أي مدينة أخرى.')
    unit = 'day' if amount == 1 else 'days'
    return (f'I extended the total trip by {amount} {unit} to {total} days and allocated '
            f'the extra time to {city}, without reducing any other city.')


def wants_beach(message: str) -> bool:
    return (any(w in message.lower() for w in _BEACH) or
            bool(re.search(r'\bswim(?:ming)?\b', message.lower()) and not
                 re.search(r'\b(?:no|not|without)\s+(?:any\s+)?swim|\bpools?\b', message.lower())))


def wants_history(message: str) -> bool:
    return any(w in message.lower() for w in _HISTORY)


def needs_accessibility(message: str) -> bool:
    return bool(re.search(
        r'(?:wheelchair|step.free|reduced mobility|fauteuil roulant|mobilité réduite|'
        r'كرسي متحرك|الكراسي المتحركة|صعوبة الحركة|إعاقة حركية)',
        message.lower()))


def _reply_language(message: str, requested: str) -> str:
    return detect_language(message, requested)


def _budget_egp(message: str) -> tuple[int | None, bool]:
    """Read an explicit EGP number but flag confusing '15000 ألف' expressions."""
    t = message.lower().replace(',', '').replace('،', '')
    t = t.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789'))
    if not any(w in t for w in ('جنيه', 'egp', 'pound')):
        return None, False
    match = re.search(r'(?<!\d)(\d{1,9})\s*(?:الف|ألف|آلاف)?\s*(?:جنيه|egp|pounds?)', t)
    if not match:
        return None, False
    value = int(match.group(1))
    fragment = t[match.start():match.end()]
    thousands = bool(re.search(r'(?:الف|ألف|آلاف)', fragment))
    if thousands and value >= 1000:
        return None, True
    return value * (1000 if thousands else 1), False



def _budget_usd(message: str) -> int | None:
    """Extract a *stated* USD travel budget; never convert FX or infer prices."""
    t = _digits(message).replace(',', '').replace('،', '')
    patterns = (
        r'(?:\busd\s*|\$\s*)(\d{1,7})(?!\d)',
        r'(?<!\d)(\d{1,7})\s*(?:\busd\b|dollars?\b|دولار(?:ات)?)(?!\w)',
    )
    for pattern in patterns:
        m = re.search(pattern, t)
        if m:
            val = int(m.group(1))
            return val if 1 <= val <= 1000000 else None
    return None


def _beach_duration(message: str, days: int) -> int | None:
    t = _digits(message)
    swimming = swimming_days(message)
    if swimming:
        # The first coastal day can be consumed by the transfer. Keep the
        # requested full swimming days separate from that estimated travel day.
        return min(days - 1, swimming + 1)
    if not wants_beach(t) and not any(c in t for c in ('hurghada','الغردقة','الغردقه','sharm','شرم الشيخ','dahab','دهب')):
        return None
    explicit = _explicit_phase_days(t, 'beach')
    if explicit and explicit < days:
        return explicit
    cultural = _explicit_phase_days(t, 'culture')
    if cultural and cultural < days:
        return days - cultural
    if re.search(r'(?:first week|week one|اول اسبوع|أول أسبوع|الأسبوع الأول).{0,55}(?:beach|sea|بحر|شاطئ)', t):
        return 7 if days > 7 else None
    # Informal "a week at the beach" without a numeric expression.
    one_week = r'(?:اسبوع|أسبوع|7\s*(?:days?|ايام|أيام)|one week|a week|seven days)'
    beach = r'(?:بحر|شاطئ|شواطئ|beach|red sea|seaside|coast)'
    if re.search(one_week + r'.{0,80}' + beach, t) or re.search(beach + r'.{0,80}' + one_week, t):
        return 7 if days > 7 else None
    return None


def _standard_state(days: int, history: bool, beach: bool, cities: list[str], message: str = '', budget_egp: int | None = None, city_allocations: list[tuple[str, int]] | None = None):
    anchors = required_places(message)
    cities = list(cities)
    if anchors and 'Giza' not in cities and not city_allocations:
        cities.append('Giza')
    beach_cities = [x for x in cities if x in ('Hurghada', 'Sharm El Sheikh', 'Dahab', 'Alexandria')]
    historic_cities = [x for x in cities if x not in beach_cities]
    family = bool(re.search(r'(?:طفل(?:ين|ان|ة|ين)?|أطفال|اطفال|عائلي|عائلية|عيلة|عايلة|عيلتي|عائلتي|أسرتي|اسرتي|family|kids?|children|toddler|bébé|enfants?)', message.lower()))
    pace = _requested_pace(message) or 'balanced'
    mixed_with_city = beach and bool(historic_cities)
    if city_allocations:
        coastal = {'Hurghada', 'Sharm El Sheikh', 'Dahab', 'Alexandria'}
        phases = []
        for city, count in city_allocations:
            coast = city in coastal
            kind = 'beach' if coast else ('history' if history else 'mixed')
            interests = ['beaches', 'nature'] if coast else (['history', 'culture', 'museums'] if history else ['culture', 'food', 'history'])
            phases.append({'kind': kind, 'days': count, 'cities': [city], 'interests': interests})
    elif (history or mixed_with_city) and beach and days >= 2:
        bdays = _beach_duration(message, days) or days // 2
        bdays = min(days - 1, max(1, bdays))
        hdays = days - bdays
        first_beach = bool(re.search(r'(?:first week|week one|اول اسبوع|أول أسبوع).{0,35}(?:beach|sea|بحر|شاطئ)', message.lower()))
        # For a short, relaxed family trip, avoid adding a third city and
        # another transfer unless the visitor actually named it.
        suggested_history = ['Cairo'] if family and days <= 10 else ['Cairo', 'Luxor']
        cultural = {'kind': 'history' if history else 'mixed', 'days': hdays,
                    'cities': historic_cities or suggested_history,
                    'interests': ['history', 'culture', 'museums'] if history else ['culture', 'food', 'history']}
        coastal = {'kind': 'beach', 'days': bdays, 'cities': beach_cities or ['Hurghada'],
                   'interests': ['beaches', 'nature']}
        phases = [coastal, cultural] if first_beach else [cultural, coastal]
    elif beach:
        phases = [{'kind': 'beach', 'days': days, 'cities': beach_cities or ['Hurghada'], 'interests': ['beaches', 'nature']}]
    else:
        phases = [{'kind': 'history' if history else 'mixed', 'days': days,
                   # Alexandria can be a cultural stop even when the visitor
                   # did not ask for beach time. Keep every named destination.
                   'cities': cities or ['Cairo'], 'interests': ['history', 'culture'] if history else ['culture', 'nature']}]
    return {'days': days, 'phases': phases, 'pace': pace, 'family': family, 'budget_egp': budget_egp,
            'accessibility_needs': needs_accessibility(message),
            'required_place_ids': anchors, 'swimming_days': swimming_days(message),
            'day_overrides': {1: {'max_stops': 0, 'family_friendly': family}} if late_arrival(message) else {}}


def _extract_gemini(message: str, state: dict | None, available: set[str], *, provider: str = 'gemini'):
    """Optional bounded JSON patch. Server performs all authoritative validation."""
    instructions = ("Extract user travel intent; return JSON object only. Never invent destination names. "
                    "Known cities: " + ', '.join(sorted(available)) + '. '
                    'Schema keys: action (plan/edit/question), days (integer or null), history (boolean), '
                    'beach (boolean), city_preferences (array of exact city names), '
                    'replace_from (city name or empty string), replace_to (city name or empty string). '
                    'Use empty or null for things user did not say. Changes refer to existing state.')
    generator = generate_openai if provider == 'openai' else generate
    response = generator(json.dumps({'message': message, 'current_trip': state}, ensure_ascii=False),
                         instructions, json_mode=True, max_tokens=450)
    data = json.loads(response)
    return data if isinstance(data, dict) else {}


def _explicit_replacement(message: str, state: dict, available: set[str]) -> tuple[str | None, str | None]:
    """Only replace cities when the traveler explicitly says WHICH city to swap.

    A model-proposed patch is not evidence of user authorization. The old city
    must be present in the trip and both names must be in the user's own text.
    """
    text = _digits(message)
    hits = []
    for alias, canonical in sorted(_CITY_ALIASES.items(), key=lambda pair: -len(pair[0])):
        if canonical not in available:
            continue
        for match in re.finditer(re.escape(alias), text):
            # Avoid an English alias matching inside an unrelated English word.
            if alias[0].isascii() and alias[0].isalpha():
                left = text[match.start()-1:match.start()]
                right = text[match.end():match.end()+1]
                if (left and left.isascii() and left.isalpha()) or (right and right.isascii() and right.isalpha()):
                    continue
            hits.append((match.start(), match.end(), canonical))
    hits.sort(key=lambda x: (x[0], -(x[1]-x[0])))
    ordered = []
    for hit in hits:
        if not any(hit[0] >= h[0] and hit[1] <= h[1] for h in ordered):
            ordered.append(hit)
    present = {city for phase in state['phases'] for city in phase['cities']}
    for index, old in enumerate(ordered):
        if old[2] not in present:
            continue
        prefix = text[max(0, old[0]-45):old[0]]
        if not re.search(r'(?:\b(?:replace|swap|switch|change|substitute)\b|بدل|استبدل|غير|غيّر|حول|حوّل)\s*$', prefix):
            continue
        for new in ordered[index+1:]:
            if new[0] - old[1] > 30 or new[2] == old[2]:
                continue
            between = text[old[1]:new[0]]
            if re.fullmatch(r'\s*(?:with|to|for|instead of|ب|ل|إلى|الى|بـ|ب\s*|ل\s*)\s*', between):
                return old[2], new[2]
    return None, None


def _transition_error(previous: dict, updated: dict, message: str, available: set[str]) -> str | None:
    """The backend, not the LLM, decides whether a state mutation is valid.

    Fail closed on unintended city replacements, invalid phase types and any
    unrelated field changes; failed edits keep the previous trip untouched.
    """
    # Prevent a future patch/refactor from modifying duration or phase allocations
    # while processing an unrelated request (e.g. updating only a budget).
    mentioned_total = total_days(message)
    beach_days = _explicit_phase_days(message, 'beach')
    land_days = _explicit_phase_days(message, 'culture')
    explicit_total = bool(re.search(
        r'(?:whole\s+trip|entire\s+trip|total\s+(?:trip\s+)?duration|'
        r'الرحلة\s*(?:كلها|كاملة|بكاملها)?|مدة\s+الرحلة)', message.lower()))
    duration_verb = bool(re.search(
        r'(?:\b(?:change|make|set|extend|shorten|increase|reduce)\b|خلي|خليه|زود|قلل)',
        message.lower()))
    if updated['days'] != previous['days']:
        authorized_total = (
            mentioned_total == updated['days'] and
            ((explicit_total or duration_verb) or
             (beach_days is not None and land_days is not None and
              beach_days + land_days == updated['days']))
        )
        if not authorized_total:
            return 'trip duration was changed without an explicit request'
    if [p['days'] for p in updated['phases']] != [p['days'] for p in previous['phases']]:
        if not (updated['days'] != previous['days'] or
                beach_days is not None or land_days is not None):
            return 'phase allocation changed without an explicit request'
    phases = updated.get('phases', [])
    if not phases or sum(p['days'] for p in phases) != updated['days']:
        return 'phase durations do not match trip duration'
    if not 1 <= updated['days'] <= 30:
        return 'trip duration out of supported range'
    if len(phases) != len(previous['phases']):
        return 'unrequested phase structure change'
    coastal = {'Hurghada', 'Sharm El Sheikh', 'Dahab', 'Alexandria'}
    requested_interests = _interest_edit(previous, message, available)
    old_cities = [p['cities'] for p in previous['phases']]
    new_cities = [p['cities'] for p in phases]
    for index, (old, new) in enumerate(zip(previous['phases'], phases)):
        if new['kind'] != old['kind'] or new['interests'] != requested_interests.get(index, old['interests']):
            return 'unrequested phase type or interests change'
        if new['days'] < len(new['cities']) or not new['cities'] or len(new['cities']) != len(set(new['cities'])):
            return 'invalid number of days or duplicate cities'
        if any(city not in available for city in new['cities']):
            return 'unavailable city'
        if new['kind'] == 'beach' and any(city not in coastal for city in new['cities']):
            return 'destination is incompatible with the beach phase'
    if old_cities != new_cities:
        old, new = _explicit_replacement(message, previous, available)
        removed = {c for phase in old_cities for c in phase} - {c for phase in new_cities for c in phase}
        added = {c for phase in new_cities for c in phase} - {c for phase in old_cities for c in phase}
        add_command = bool(re.search(r'(?:\b(?:add|include)\b|ضيف|اضف|أضف)\s*', message.lower()))
        if removed:
            if not old or not new or removed != {old} or added != {new}:
                return 'destination replacement was not explicitly authorized'
        elif added:
            if not add_command or not added.issubset(set(mentioned_cities(message, available))):
                return 'destination addition was not explicitly authorized'
        else:
            return 'unexpected destination reorder'
    if previous['budget_egp'] != updated['budget_egp']:
        budget, ambiguous = _budget_egp(message)
        if ambiguous or budget != updated['budget_egp']:
            return 'unrequested budget update'
    if previous.get('budget_usd') != updated.get('budget_usd'):
        if _budget_usd(message) != updated.get('budget_usd'):
            return 'unrequested USD budget update'
    if previous['family'] != updated['family'] and not re.search(r'(?:kids?|children|family|طفلين|طفلان|عيلة|عائلة)', message.lower()):
        return 'unrequested family preference update'
    if previous['pace'] != updated['pace']:
        if _pace_edit(previous, message, available) != updated['pace']:
            return 'unrequested pace update'
    if previous.get('accessibility_needs', False) != updated.get('accessibility_needs', False):
        return 'unrequested accessibility requirement change'
    if previous.get('lighter_cities', []) != updated.get('lighter_cities', []):
        requested_city = _lighter_city_request(message, previous, available)
        planned_after = {city for phase in updated['phases'] for city in phase['cities']}
        retained = [city for city in previous.get('lighter_cities', []) if city in planned_after]
        expected = list(dict.fromkeys([*retained, requested_city])) if requested_city else retained
        if updated.get('lighter_cities', []) != expected:
            return 'unrequested city activity change'
    return None


def _explicit_day_transfer(state: dict, message: str, available: set[str]) -> dict | None:
    """Move a stated number of days from an existing city to a new city.

    This intentionally covers a narrow, independently verifiable utterance,
    rather than accepting a speculative LLM modification of a trip. Duration,
    budget and all previously specified preferences remain unchanged.
    """
    t = _digits(message.strip()).lower()
    # Unambiguous redistribution between two EXISTING single-city phases.
    # This is not a new itinerary: retain all other preferences and the total.
    number = r'(?:يومين|\d{1,2}\s*(?:يوم|أيام|ايام)|\d{1,2}\s*days?)'
    arabic_move = re.fullmatch(
        rf'(?:انقل|حوّل|حول)\s+({number})\s+من\s+(.+?)\s+(?:إلى\s*|الى\s*|ل\s*)(.+?)\s*[.؟!]*',
        t, flags=re.I)
    # Common Egyptian Arabic phrasing: "شيل يومين من الأقصر وحطهم في الغردقة".
    colloquial_move = re.fullmatch(
        rf'(?:شيل|احذف)\s+({number})\s+من\s+(.+?)\s+'
        rf'(?:وحط(?:هم|ها)?|وضع(?:هم|ها)?|وضيف(?:هم|ها)?|واضف(?:هم|ها)?)\s+'
        rf'(?:في|على|ل|لل|الى|إلى)\s*(.+?)\s*[.؟!]*', t, flags=re.I)
    english_move = re.fullmatch(
        rf'(?:move|transfer|shift)\s+({number})\s+from\s+(.+?)\s+to\s+(.+?)\s*[.!?]*',
        t, flags=re.I)
    move = arabic_move or colloquial_move or english_move
    if move:
        count_raw, source_raw, target_raw = (s.strip().lower() for s in move.groups())
        amount = 2 if count_raw == 'يومين' else int(re.match(r'\d{1,2}', count_raw).group())
        source = _CITY_ALIASES.get(source_raw)
        target = _CITY_ALIASES.get(target_raw)
        if target is None:
            # The Arabic destination prefix may be attached: للغردقة.
            target = _CITY_ALIASES.get('ل' + target_raw)
        if target is None and target_raw.startswith('ل'):
            target = _CITY_ALIASES.get('ال' + target_raw[1:])
        if (not source or not target or source == target or amount < 1
                or source not in available or target not in available):
            return None
        donor = next((i for i, p in enumerate(state['phases']) if p['cities'] == [source]), None)
        receiver = next((i for i, p in enumerate(state['phases']) if p['cities'] == [target]), None)
        if donor is None or receiver is None or state['phases'][donor]['days'] - amount < 1:
            return None
        updated = deepcopy(state)
        updated['phases'][donor]['days'] -= amount
        updated['phases'][receiver]['days'] += amount
        return updated
    qty = r'(يومين|\d{1,2}\s*(?:يوم|أيام|ايام))'
    pattern = (rf'\s*(?:ضيف|اضف|أضف)\s+{qty}\s+(?:في|ل|لل)\s+'
               rf'(.+?)\s+بدل\s+{qty}\s+من\s+(.+?)\s*[.؟!]*')
    found = re.fullmatch(pattern, t, flags=re.I)
    if not found:
        return None
    def quantity(raw):
        if raw == 'يومين':
            return 2
        m = re.match(r'\d{1,2}', raw)
        return int(m.group()) if m else 0
    count, requested_city, donor_count, from_city = found.groups()
    amount = quantity(count)
    if amount < 1 or amount != quantity(donor_count):
        return None
    source = _CITY_ALIASES.get(from_city.strip().lower())
    target = _CITY_ALIASES.get(requested_city.strip().lower())
    if not source or not target or source == target or source not in available or target not in available:
        return None
    if any(target in p['cities'] for p in state['phases']):
        return None  # More complex multi-phase reallocations need clarification.
    index = next((i for i,p in enumerate(state['phases']) if p['cities']==[source]), None)
    if index is None or state['phases'][index]['days']-amount < 1 or len(state['phases'])>=5:
        return None
    updated = deepcopy(state)
    updated['phases'][index]['days'] -= amount
    coastal = {'Hurghada', 'Sharm El Sheikh', 'Dahab', 'Alexandria'}
    if target in coastal:
        kind, interests = 'beach', ['beaches', 'nature']
    else:
        kind, interests = 'mixed', ['culture', 'history']
    updated['phases'].insert(index+1, {'kind':kind,'days':amount,'cities':[target],'interests':interests})
    return updated


def _city_increase_followup(request, message: str, state: dict, available: set[str]) -> dict | None:
    reply = message.lower().strip(' .!؟?')
    extend = re.fullmatch(
        r'(?:زود|زيد|مدد)\s+(?:(?:الإجمالي|الاجمالي)|(?:إجمالي|اجمالي)\s+(?:مدة\s+)?الرحلة|مدة\s+الرحلة)'
        r'|extend\s+(?:the\s+)?(?:whole\s+trip|entire\s+trip|trip|total(?:\s+duration)?)'
        r'|increase\s+the\s+total(?:\s+duration)?', reply,
    )
    transfer = re.fullmatch(
        r'(?:انقل(?:ه|ها|هم)?\s+من|(?:move|transfer)\s+(?:(?:it|them|the\s+days?)\s+)?from)\s+(.+)', reply,
    )
    if not extend and not transfer:
        return None
    # An exact named source is required. Allow other transfer requests (e.g.
    # with an explicit destination) to continue through the normal router.
    donor = _CITY_ALIASES.get(transfer[1]) if transfer else None
    if transfer and not donor:
        return None
    arabic = request.language == 'Arabic'
    unchanged = {'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
    pending = _pending_city_increase(request.history)
    if not pending:
        return {**unchanged, 'answer': (
            'لسه ما عدّلتش رحلتك. قل لي عايز تزود كام يوم ولأي مدينة، ومن أنهي مدينة لو هتنقل أيام.'
            if arabic else 'Your trip is unchanged. Tell me how many days to add and to which city, '
            'and name the source city if you want to move days.')}
    amount, city = pending
    if extend:
        updated = _apply_relative_extension(state, amount, city if city in available else None)
        if updated is None:
            return {**unchanged, 'answer': (
                'الزيادة دي مش ممكنة في الخطة الحالية. اتأكد إن المدينة موجودة في الرحلة وإن الإجمالي ما يعدّيش 30 يوم.'
                if arabic else 'That extension does not fit your current plan. Check that the city is '
                'on your itinerary and the total stays within 30 days.')}
        answer = _extended_trip_answer(amount, updated['days'], city, arabic)
    else:
        updated = _explicit_day_transfer(state, f'Move {amount} days from {donor} to {city}', available)
        if updated is None:
            return {**unchanged, 'answer': (
                'النقل ده مش ممكن بتوزيع الأيام الحالي. تأكد إن المدينتين في الرحلة وإن المدينة اللي هتنقل منها هيفضل فيها يوم على الأقل.'
                if arabic else 'That transfer does not fit your current allocation. Both cities must be on '
                'the itinerary, and at least one day must remain in the source city.')}
        unit = 'day' if amount == 1 else 'days'
        answer = (f'نقلت {amount} يوم من {CITY_AR.get(donor, donor)} إلى {CITY_AR.get(city, city)}. '
                  f'إجمالي الرحلة {updated["days"]} يوم.'
                  if arabic else f'I moved {amount} {unit} from {donor} to {city}. '
                  f'Your trip still totals {updated["days"]} days.')
    checked = TripState.model_validate(updated).model_dump()
    itinerary = _make_plan(checked, 'ar' if arabic else 'en')
    return {'answer': answer, 'mode': 'local-planner', 'sources': itinerary.get('sources', []),
            'trip_state': checked, 'itinerary': itinerary}


def _lighter_city_request(message: str, state: dict, available: set[str]) -> str | None:
    """Recognize a request to reduce activity in exactly one existing city."""
    if not re.search(
        r'\b(?:easier|lighter|less\s+busy|slower|gentler|fewer\s+(?:stops|visits)|relaxed)\b|'
        r'خفف|أخف|اخف|أهدى|اهدى|مريح|أقل\s+(?:زيارات|أماكن)|اقل\s+(?:زيارات|اماكن)',
        message.lower(), re.I,
    ):
        return None
    named = mentioned_cities(message, available)
    planned = {city for phase in state['phases'] for city in phase['cities']}
    return named[0] if len(named) == 1 and named[0] in planned else None


def _interest_edit(state: dict, message: str, available: set[str]) -> dict[int, list[str]]:
    """Turn explicit feedback into a bounded change to existing trip interests."""
    text = message.lower().strip(' .!?؟،')
    opinion = bool(re.search(
        r'\b(?:i|we)\s+(?:prefer|like|love|want)\b|\b(?:prefer|focus on|prioriti[sz]e|more)\b|'
        r'je préfère|nous préférons|j.aime|plus de|'
        r'أفضل|افضل|أحب|احب|بحب|عايز|أريد|اريد|ركز|أكتر|اكثر', text,
    ))
    bare_choice = text in {'museums', 'museum', 'history', 'markets', 'market', 'food',
                           'musées', 'musees', 'marchés', 'marches', 'cuisine', 'histoire',
                           'المتاحف', 'متاحف', 'الآثار', 'الاثار', 'الأسواق', 'الاسواق', 'اسواق', 'الأكل', 'الاكل',
                           'المتاحف والآثار', 'المتاحف والاثار', 'الأسواق والأكل المحلي',
                           'الاسواق والاكل المحلي', 'markets and local food', 'museums and history'}
    if not (opinion or bare_choice):
        return {}
    if re.search(r'\bmuseums?\b|musées|musees|متاحف|المتاحف', text):
        interests = ['museums']
    elif re.search(r'\b(?:markets?|food)\b|marchés|marches|cuisine|أسواق|اسواق|الأكل|الاكل', text):
        interests = ['food']
    elif re.search(r'\bhistory\b|histoire|آثار|اثار', text):
        interests = ['history']
    else:
        return {}
    named = mentioned_cities(message, available)
    if named:
        # A phase may contain multiple cities. Do not change Luxor when the
        # visitor asked specifically for Cairo; ask for scope instead.
        targets = [i for i, phase in enumerate(state['phases'])
                   if len(phase['cities']) == 1 and phase['cities'][0] in named and phase['kind'] != 'beach']
        if len(targets) != len(named):
            return {}
    else:
        targets = [i for i, phase in enumerate(state['phases']) if phase['kind'] != 'beach']
    return {index: interests for index in targets}


def _requested_pace(message: str) -> str | None:
    """Read an explicit pace preference from a new or existing trip request."""
    text = message.lower()
    if re.search(r'\b(?:more relaxed|slower|gentler|less busy|relaxed pace|not too hectic|not exhausting|easy pace)\b|plus tranquille|rythme plus lent|أهدى|اهدى|أبطأ|ابطأ|وتيرة هادئة|(?:رحلة|الرحلة)[^\n.!؟]{0,20}مريحة|الرحلة هادية|الرحلة خفيفة|(?:مش|ما)\s+(?:عايزين|عايز|نحب|نريد)[^\n.!؟]{0,45}(?:مرهق|زحمة|متعب)', text):
        return 'relaxed'
    if re.search(r'\b(?:more packed|faster pace|more activities)\b|وتيرة أسرع|زيارات أكتر|زيارات اكثر', text):
        return 'packed'
    if re.search(r'\b(?:balanced pace|keep it balanced)\b|وتيرة متوازنة|خليها متوازنة', text):
        return 'balanced'
    return None


def _pace_edit(state: dict, message: str, available: set[str]) -> str | None:
    """Only a whole-trip pace request may alter the global pace setting."""
    if mentioned_cities(message, available):
        return None
    return _requested_pace(message)


def _feedback_question(state: dict, language: str, message: str, available: set[str]) -> str:
    land = any(phase['kind'] != 'beach' for phase in state['phases'])
    if land and _interest_edit(state, message, available) and not _pace_edit(state, message, available):
        return ('تحب وتيرة الرحلة كلها أهدى، ولا التوزيع الحالي مناسب؟' if language == 'Arabic' else
                'Préférez-vous un rythme plus tranquille pour tout le voyage, ou le rythme actuel vous convient-il ?' if language == 'French' else
                'Would you like the whole trip at a more relaxed pace, or is the current pace right for you?')
    if land and not _pace_edit(state, message, available):
        return ('في أيام المدن التاريخية، تفضّل المتاحف والآثار ولا الأسواق والأكل المحلي؟' if language == 'Arabic' else
                'Dans les villes historiques, préférez-vous les musées et l’histoire, ou les marchés et la cuisine locale ?' if language == 'French' else
                'For the historic cities, do you prefer museums and history or markets and local food?')
    return ('هل توزيع الأيام مناسب، ولا تحب تعديل يوم أو مدينة محددة؟' if language == 'Arabic' else
            'Cette répartition des jours vous convient-elle, ou souhaitez-vous modifier une ville ou un jour précis ?' if language == 'French' else
            'Does this day split work for you, or would you like to change a specific city or day?')


def _route_choices(days: int, language: str) -> str:
    if language == 'Arabic':
        return (f'فهمت إن الرحلة {days} يوم. تحب تزور أنهي مدن؟ '
                'لو محتار، أقترح القاهرة والأقصر للآثار، أو القاهرة والغردقة لو عايز آثار وبحر. '
                'لسه ما عملتش خطة قبل ما تحدد اختيارك.')
    if language == 'French':
        return (f'Je note {days} jours. Quelles villes souhaitez-vous visiter ? '
                'Je propose Le Caire et Louxor pour l’histoire, ou Le Caire et Hurghada pour l’histoire et la mer. '
                'Je n’ai pas encore créé d’itinéraire.')
    return (f'I have {days} days for your trip. Which cities would you like to include? '
            'I suggest Cairo and Luxor for history, or Cairo and Hurghada for history and the sea. '
            'I have not created an itinerary until you choose.')


def _requested_day(message: str) -> int | None:
    """Find a request to explain an existing day, not to change trip length."""
    text = _digits(message.lower()).strip(' .!?؟')
    if re.search(r'\b(?:add|extend|increase|move|transfer|replace|make|change|set|reduce)\b|زود|زيد|انقل|بدل|غيّر|غير|احذف|شيل|خلي|قلل|خفف', text):
        return None
    return _day_number(text)


_ARABIC_DAY_ORDINALS = {
    'أول': 1, 'اول': 1, 'ثاني': 2, 'تاني': 2, 'ثالث': 3, 'تالت': 3, 'رابع': 4,
    'خامس': 5, 'سادس': 6, 'سابع': 7, 'ثامن': 8, 'تامن': 8, 'تاسع': 9, 'عاشر': 10,
}
_ARABIC_ORDINAL_PATTERN = '|'.join(_ARABIC_DAY_ORDINALS)
_ENGLISH_DAY_ORDINALS = {'one': 1, 'first': 1, 'two': 2, 'second': 2, 'three': 3, 'third': 3}
_DAY_REFERENCE = re.compile(
    r'\b(?:اليوم|يوم)\s*(?:رقم\s*)?(\d{1,2})\b|'
    rf'\b(?:اليوم|يوم)\s+ال({_ARABIC_ORDINAL_PATTERN})\b|'
    rf'\b(?:ال)?({_ARABIC_ORDINAL_PATTERN})\s+يوم\b|'
    r'\bday\s*(\d{1,2}|one|two|three|first|second|third)\b|'
    r'\b(first|second|third)\s+day\b'
)


def _day_number(text: str) -> int | None:
    match = _DAY_REFERENCE.search(_digits(text.lower()))
    if not match:
        return None
    value = next(part for part in match.groups() if part)
    if value.isdigit():
        return int(value)
    return _ARABIC_DAY_ORDINALS.get(value) or _ENGLISH_DAY_ORDINALS.get(value)


def _single_activity_day_edit(message: str) -> int | None:
    """Recognize an explicit one-activity edit without treating it as a new trip."""
    text = _digits(message.lower())
    if not re.search(r'\b(?:make|change|set|keep|reduce|limit)\b|خلي|غير|غيّر|خفف|قلل', text):
        return None
    if not re.search(r'(?:نشاط|زيارة|مكان)\s*(?:واحد|واحدة|1)\b|'
                     r'\b(?:one|single|1)\s+(?:family(?:[- ]friendly)?\s+)?(?:activity|stop|visit)\b', text):
        return None
    return _day_number(text)


def _requested_day_reset(message: str) -> int | None:
    text = _digits(message.lower().replace('ّ', '')).strip(' .!?؟')
    match = _DAY_REFERENCE.search(text)
    if not match:
        return None
    prefix, suffix = text[:match.start()].strip(), text[match.end():].strip()
    if prefix in ('restore', 'reset', 'please restore', 'please reset', 'رجع', 'رجعلي', 'أعد', 'اعد'):
        if suffix in ('', 'to its original plan', 'to the original plan', 'زي ما كان', 'زي الأول', 'زي الاول', 'لخطته الأصلية'):
            return _day_number(text)
    return None


def _preview_day_edit(state, day, override, lang):
    updated = deepcopy(state)
    overrides = updated.setdefault('day_overrides', {})
    if override is None:
        overrides.pop(day, None)
    else:
        overrides[day] = override
    updated = TripState.model_validate(updated).model_dump()
    itinerary = _make_plan(updated, lang)
    before = _make_plan(state, lang)['days']
    after = itinerary['days']
    if any(original != revised for original, revised in zip(before, after, strict=True) if original['day'] != day):
        raise ValueError('A single-day edit would also change another day')
    return updated, itinerary


def _day_edit_conflict(state, day, language):
    arabic = language == 'Arabic'
    answer = (f'تعديل اليوم {day} هيأثر على أيام تانية أو يتعارض مع معلم أو سباحة طلبتها. '
              'تحب تختار يومًا مختلفًا؟ الخطة زي ما هي.' if arabic else
              f'Changing Day {day} would affect other days or conflict with a requested attraction or swimming day. '
              'Would you like to pick a different day? Your itinerary is unchanged.')
    return {'answer': answer, 'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}


def _single_activity_answer(day, place, family_day, language):
    if language == 'Arabic':
        activity = 'نشاط واحد مناسب للأطفال' if family_day else 'نشاط واحد'
        rest = '، مع وقت راحة' if family_day else ''
        return f'عدّلت اليوم {day} إلى {activity}: {place["name_ar"]}{rest}. باقي الأيام والمدن كما هي.'
    activity = 'family-friendly activity' if family_day else 'activity'
    return f'I changed Day {day} to one {activity}: {place["name"]}. Other days and cities are unchanged.'


_TRIP_REVIEW = re.compile(
    r'(?:(?:ممكن|لو سمحت)\s+)?ت?(?:ظبط(?:لي|لنا)?|اضبط(?:لي)?|رتب(?:لي|لنا)?|راجع(?:لي)?)\s+'
    r'(?:الدنيا|الرحل[ةه]|رحلتي|رحلتنا|البرنامج|الخطة)(?:\s+(?:كده|كدا|لو سمحت))?'
    r'|(?:(?:can|could) you\s+|please\s+)?(?:review|improve|fix|organize|sort out)\s+'
    r'(?:my|our|the)\s+(?:trip|itinerary|plan)(?:\s+please)?'
)
_REVIEW_APPROVAL = re.compile(
    r'(?:(?:أيوه|ايوه|تمام|ماشي)[,،]?\s+)?(?:نفذ(?:ه| الاقتراح)?|طبق الاقتراح|اعمل كد[ها])'
    r'|(?:yes[,]?\s+)?(?:apply (?:it|the suggestion)|go ahead|do (?:it|that))'
)


def _review_text(message):
    return re.sub(r'[\u064b-\u065f\u0670]', '', message.lower()).strip(' .!؟?،')


def _day_review_question(day, place, language):
    number, visits = day['day'], len(day['stops'])
    if language == 'Arabic':
        city = CITY_AR.get(day['city'], day['city'])
        return (f'اليوم {number} في {city} فيه {visits} زيارات. أقترح نكتفي بزيارة {place["name_ar"]} '
                'ونسيب باقي اليوم مفتوح. تحب أطبّق التعديل؟ قل «نفّذ الاقتراح».')
    return (f'Day {number} in {day["city"]} has {visits} stops. I suggest making {place["name"]} '
            'the only stop and leaving the rest of the day free. To make that change, say “Apply the suggestion.”')


def _trip_review_reply(request, message, state):
    normalized = _review_text(message)
    review = _TRIP_REVIEW.fullmatch(normalized)
    confirmation = _REVIEW_APPROVAL.fullmatch(normalized)
    previous_answer = ''
    if confirmation and len(request.history) >= 2:
        previous, proposed = request.history[-2:]
        if (previous.role == 'user' and proposed.role == 'assistant'
                and _TRIP_REVIEW.fullmatch(_review_text(previous.content))):
            previous_answer = proposed.content
    if not review and not (state and confirmation):
        return None

    arabic = request.language == 'Arabic'
    unchanged = {'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
    if not state:
        return {**unchanged, 'answer': (
            'نظبّطها سوا. هتقضي كام يوم في مصر؟ مين مسافر معاك، وفيه مدن أو أماكن حابب تزورها؟'
            if arabic else 'Let’s build your trip. How many days will you spend in Egypt, '
            'who is traveling, and which cities or places would you like to visit?')}
    if not review and not previous_answer:
        return {**unchanged, 'answer': (
            'أنهي تعديل تقصد؟ قولّي التعديل أو اطلب مني أراجع الرحلة معاك. الجدول زي ما هو.'
            if arabic else 'Which change do you mean? Tell me the edit or ask me to review the trip. '
            'Your itinerary is unchanged.')}

    language = 'ar' if arabic else 'en'
    days = _make_plan(state, language)['days']
    candidates = sorted(
        (day for day in days if len(day['stops']) > 1 and not day.get('travel')
         and day['day'] not in state['day_overrides']),
        key=lambda day: -day['estimated_activity_minutes'],
    )
    for day in candidates:
        number = day['day']
        try:
            updated, itinerary = _preview_day_edit(
                state, number, {'max_stops': 1, 'family_friendly': state['family']}, language,
            )
        except ValueError:
            continue
        stops = itinerary['days'][number - 1]['stops']
        if not stops:
            continue
        place = stops[0]['place']
        if review:
            return {**unchanged, 'answer': _day_review_question(day, place, request.language)}
        if previous_answer in (_day_review_question(day, place, 'Arabic'),
                               _day_review_question(day, place, 'English')):
            return {'answer': _single_activity_answer(number, place, state['family'], request.language),
                    'mode': 'local-planner', 'sources': itinerary['sources'],
                    'trip_state': updated, 'itinerary': itinerary}
        break
    return {**unchanged, 'answer': (
        'تحب أراجع يوم معيّن معاك، ولا عندك تفضيل للأنشطة أو توزيع الأيام؟ الجدول زي ما هو.'
        if arabic else 'Would you like to review a specific day, adjust the activities, or revisit '
        'the city split? Your itinerary is unchanged.')}


def _explain_day(state: dict, day_number: int, language: str) -> dict:
    """Answer a day follow-up from the validated itinerary instead of generic RAG."""
    if day_number < 1 or day_number > state['days']:
        answer = (f'الرحلة الحالية {state["days"]} يوم، فمفيش يوم {day_number} في الخطة. تحب تغيّر إجمالي المدة؟'
                  if language == 'Arabic' else
                  f'The current trip has {state["days"]} days, so there is no day {day_number}. Would you like to extend it?')
        return {'answer': answer, 'mode': 'needs-clarification', 'sources': [],
                'trip_state': state, 'itinerary': None}
    itinerary = _make_plan(state, 'ar' if language == 'Arabic' else 'en')
    day = itinerary['days'][day_number - 1]
    city = CITY_AR.get(day['city'], day['city']) if language == 'Arabic' else day['city']
    if language == 'Arabic':
        lines = [f'اليوم {day_number} في {city}:']
        if day.get('travel'):
            lines.append('فيه انتقال من مدينة تانية؛ وقت الانتقال تقديري ويتأكد قبل الحجز.')
        if day['stops']:
            lines.extend(f'{i}. {stop["place"]["name_ar"]} — حوالي {stop["suggested_visit_minutes"]} دقيقة للزيارة.'
                         for i, stop in enumerate(day['stops'], 1))
            lines.append('الترتيب والمدة مقترحان، وتأكد من المواعيد والتذاكر قبل الخروج.')
        else:
            lines.append(day.get('note') or 'ده يوم حر؛ مفيش زيارة موثقة مناسبة أضيفها من دليلنا.')
            lines.extend(f'فكرة اختيارية: {idea}' for idea in day.get('activity_ideas', [])[:2])
        lines.append(f'لو عايز اليوم أخف، قل: خفف أيام {city}.')
    else:
        lines = [f'Day {day_number} in {city}:']
        if day.get('travel'):
            lines.append('There is an intercity transfer; confirm the actual timing before booking.')
        if day['stops']:
            lines.extend(f'{i}. {stop["place"]["name"]} — allow about {stop["suggested_visit_minutes"]} minutes.'
                         for i, stop in enumerate(day['stops'], 1))
            lines.append('The order and durations are suggestions. Check hours and tickets before you go.')
        else:
            lines.append(day.get('note') or 'This is a free day; I have no additional curated visit to assign reliably.')
            lines.extend(f'Optional idea: {idea}' for idea in day.get('activity_ideas', [])[:2])
        lines.append(f'If this day feels busy, say: Make {city} days lighter.')
    sources = [{'number': i, 'id': stop['place']['id'], 'title': stop['place']['name'],
                'title_ar': stop['place']['name_ar'], 'url': stop['place']['source_url']}
               for i, stop in enumerate(day['stops'], 1)]
    return {'answer': '\n'.join(lines), 'mode': 'local-assistant', 'sources': sources,
            'trip_state': state, 'itinerary': None}


def _apply_edit(state, message, cities, available):
    updated = deepcopy(state)
    lighter_city = _lighter_city_request(message, state, available)
    if lighter_city:
        updated['lighter_cities'] = list(dict.fromkeys([*state.get('lighter_cities', []), lighter_city]))
    for index, interests in _interest_edit(state, message, available).items():
        updated['phases'][index]['interests'] = interests
    if pace := _pace_edit(state, message, available):
        updated['pace'] = pace
    new_days = total_days(message)
    explicit_beach = _explicit_phase_days(message, 'beach')
    explicit_culture = _explicit_phase_days(message, 'culture')
    # A phase-specific request is NOT necessarily a request to shorten the whole
    # holiday: "make the beach 7 days" must preserve the existing 14-day total.
    total_specified = bool(re.search(
        r'(?:whole\s+trip|entire\s+trip|total\s+(?:trip\s+)?duration|'
        r'الرحلة\s*(?:كلها|كاملة|بكاملها)?|مدة\s+الرحلة)'
        r'[^\d]{0,28}\d{1,3}\s*(?:days?|jours?|يوم|أيام|ايام)', _digits(message)))
    if explicit_beach is not None and explicit_culture is not None:
        # Both phases were explicitly requested: their sum determines the trip.
        # If the user also gave an incompatible overall total, do not silently
        # override either of their stated constraints.
        if total_specified and new_days != explicit_beach + explicit_culture:
            return state
        new_days = explicit_beach + explicit_culture
    elif (explicit_beach is not None or explicit_culture is not None) and not total_specified:
        new_days = state['days']
    # A duration edit is a state operation, not a fresh plan. Proportionally scale
    # phase lengths and preserve the exact sum and a minimum day per listed city.
    if new_days is not None and new_days != state['days']:
        minimums = [len(p['cities']) for p in updated['phases']]
        if not 1 <= new_days <= 30 or new_days < sum(minimums):
            return state
        weights = [p['days'] / state['days'] for p in updated['phases']]
        allocations = minimums[:]
        remaining = new_days - sum(allocations)
        quotas = [max(0, weights[i] * new_days - minimums[i]) for i in range(len(weights))]
        total_quota = sum(quotas)
        if total_quota:
            exact = [remaining * q / total_quota for q in quotas]
        else:
            exact = [remaining / len(weights)] * len(weights)
        whole = [int(q) for q in exact]
        allocations = [a + b for a, b in zip(allocations, whole)]
        extras = remaining - sum(whole)
        order = sorted(range(len(weights)), key=lambda i: -(exact[i] - whole[i]))
        for index in order[:extras]:
            allocations[index] += 1
        updated['days'] = new_days
        for phase, allocation in zip(updated['phases'], allocations):
            phase['days'] = allocation
    # Apply the requested phase split *after* any total-duration change. A valid
    # 13 Cairo + 7 Red Sea edit must never degrade into an automatic 10 + 10.
    beach_index = next((i for i, phase in enumerate(updated['phases']) if phase['kind'] == 'beach'), None)
    land_indices = [i for i, phase in enumerate(updated['phases']) if phase['kind'] != 'beach']
    if beach_index is not None and len(land_indices) == 1:
        land_index = land_indices[0]
        total = updated['days']
        if explicit_beach is not None or explicit_culture is not None:
            beach_alloc = explicit_beach if explicit_beach is not None else total - explicit_culture
            land_alloc = total - beach_alloc
            if (beach_alloc < len(updated['phases'][beach_index]['cities']) or
                    land_alloc < len(updated['phases'][land_index]['cities'])):
                return state
            updated['phases'][beach_index]['days'] = beach_alloc
            updated['phases'][land_index]['days'] = land_alloc
    budget_egp, ambiguous_budget = _budget_egp(message)
    if budget_egp is not None:
        updated['budget_egp'] = budget_egp
    budget_usd = _budget_usd(message)
    if budget_usd is not None:
        updated['budget_usd'] = budget_usd
    if re.search(r'(?:with (?:two|2) (?:kids|children)|(?:مع |عندي |معايا )?(?:طفلين|طفلان)|عيلة|عائلة|family)', message.lower()):
        updated['family'] = True
    # Never trust an LLM-suggested replacement unless the user's literal message
    # independently authorizes the old and new destination names.
    old, new = _explicit_replacement(message, state, available)
    if old and new and old != new:
        for phase in updated['phases']:
            if old in phase['cities']:
                phase['cities'] = list(dict.fromkeys(new if c == old else c for c in phase['cities']))
    if re.search(r'(?:\b(?:add|include)\b|ضيف|اضف|أضف)\s+', message.lower()) and not re.search(r'(?:one more day|another day|extra day|يوم زيادة|يوم كمان|زود يوم|ضيف يوم)', message.lower()):
        extra = [city for city in cities if not any(city in phase['cities'] for phase in updated['phases'])]
        for city in extra:
            phase = next((p for p in updated['phases'] if p['kind'] != 'beach'), updated['phases'][0])
            if len(phase['cities']) < 5 and phase['days'] > len(phase['cities']):
                phase['cities'].append(city)
    planned_after = {city for phase in updated['phases'] for city in phase['cities']}
    updated['lighter_cities'] = [city for city in updated.get('lighter_cities', []) if city in planned_after]
    return updated


def _make_plan(state: dict, lang: str):
    family_rest = (60 if any(age < 5 for age in state.get('traveler_profile', {}).get('children_ages', [])) else 45) if state['family'] else 0
    days = []
    warnings = []
    route = []
    travel_minutes = 0
    total_places = 0
    sources = []
    centres = city_centres(all_places())
    for segment in state['phases']:
        req = PlanRequest(cities=segment['cities'], days=segment['days'], interests=segment['interests'],
                          pace=state['pace'], family=state['family'], optimize_route=False, language=lang,
                          traveler_profile=state.get('traveler_profile'))
        part = build_plan(req)
        if route and part['route']:
            prev_city, city = route[-1], part['route'][0]
            if prev_city != city and prev_city in centres and city in centres:
                transfer = estimate_transfer(prev_city, city, centres)
                travel_minutes += transfer['minutes']
                warnings.append((f'Cross-phase transfer {prev_city} → {city}: about {transfer["minutes"]} minutes, estimated; verify transport schedules.'
                                 if lang == 'en' else f'الانتقال بين {CITY_AR.get(prev_city, prev_city)} و{CITY_AR.get(city, city)} حوالي {transfer["minutes"]} دقيقة تقريبية؛ تأكد من وسائل النقل.'))
                if part['days']:
                    part['days'][0]['travel'] = {'from_city': prev_city, **transfer}
                    part['days'][0]['estimated_travel_minutes'] = transfer['minutes']
        offset = len(days)
        if route and part['days'] and part['days'][0].get('travel'):
            first = part['days'][0]
            first_day_allowance = {'relaxed': 240, 'balanced': 360, 'packed': 450}[state['pace']]
            if state['family']:
                first_day_allowance -= family_rest
            # Travel to a phase consumes first-day capacity; drop stops rather than promising
            # physically impossible activity. Approximate, not live-routing.
            while first['stops'] and (first['estimated_activity_minutes'] + first['travel']['minutes'] > first_day_allowance
                                      or (state['family'] and first['travel']['minutes'] >= 180)):
                first['stops'].pop()
                first['estimated_activity_minutes'] = sum(s['suggested_visit_minutes'] for s in first['stops']) + max(0, len(first['stops']) - 1) * 30
            if not first['stops']:
                first['note'] = ('Travel day; no reliably schedulable visit left.' if lang == 'en' else 'يوم انتقال؛ لم يتبق وقت مناسب لزيارة موثوقة.')
                first['rest_minutes'] = 0
        for entry in part['days']:
            item = dict(entry)
            item['day'] += offset
            item['phase_kind'] = segment['kind']
            if item['city'] in state.get('lighter_cities', []):
                stops = list(item['stops'])
                while stops and (len(stops) > 2 or
                        sum(stop['suggested_visit_minutes'] for stop in stops) + max(0, len(stops) - 1) * 30 > 240):
                    stops.pop()
                if len(stops) < len(item['stops']):
                    item['stops'] = stops
                    item['estimated_activity_minutes'] = sum(s['suggested_visit_minutes'] for s in stops) + max(0, len(stops) - 1) * 30
                    if not stops:
                        item['rest_minutes'] = 0
                    item['note'] = ('Lighter day; removed extra stops. Treat the rest as free time.' if lang == 'en'
                                    else 'يوم أخف؛ حذفت الزيارات الزائدة وتركت وقتًا حرًا.')
            days.append(item)
        route.extend(part['route'])
        warnings.extend(part['warnings'])
        travel_minutes += part['total_travel_minutes']
        total_places += sum(len(day['stops']) for day in days[offset:])
        for entry in days[offset:]:
            for stop in entry['stops']:
                p = stop['place']
                if p['id'] not in {x['id'] for x in sources}:
                    sources.append({'id': p['id'], 'title': p['name'], 'title_ar': p['name_ar'], 'url': p['source_url']})
    # Explicit named attractions are obligations, not merely scoring hints.
    for slug in state.get('required_place_ids', []):
        if any(s['place']['id'] == slug for d in days for s in d['stops']):
            continue
        place = next((p for p in all_places() if p['id'] == slug), None)
        candidates = [d for d in days if place and d['city'] == place['city']
                      and state.get('day_overrides', {}).get(d['day'], {}).get('max_stops') != 0
                      and not any(s['place']['id'] in state.get('required_place_ids', []) for s in d['stops'])]
        selected = next((d for d in candidates if place['visit_minutes'] +
                         (d.get('travel') or {}).get('minutes', 0) + family_rest
                         <= {'relaxed': 240, 'balanced': 360, 'packed': 450}[state['pace']]), None)
        if selected is None:
            raise ValueError('The requested attraction needs a usable day in its city')
        selected['stops'] = [{'place': place, 'suggested_visit_minutes': place['visit_minutes'],
                              'matched': [], 'why': 'Explicitly requested attraction'}]
        selected['estimated_activity_minutes'] = place['visit_minutes']
        selected['rest_minutes'] = family_rest
        selected['activity_ideas'] = []
        selected['note'] = None
    # Day-specific edits apply to the built itinerary, so every other day's
    # city, stops and travel estimate remain byte-for-byte stable.
    for raw_day, preference in state.get('day_overrides', {}).items():
        index = int(raw_day) - 1
        if not 0 <= index < len(days):
            continue
        day = days[index]
        if preference['max_stops'] == 0:
            day.update(stops=[], estimated_activity_minutes=0, rest_minutes=0, activity_ideas=[],
                       note=('Arrival / rest day; no sightseeing scheduled. Any intercity transfer is shown separately.' if lang == 'en'
                             else 'يوم وصول أو راحة بلا زيارات. أي انتقال بين المدن معروض بشكل منفصل.'))
            continue
        if preference['max_stops'] != 1:
            continue
        used_elsewhere = {stop['place']['id'] for i, other in enumerate(days) if i != index
                          for stop in other['stops']}
        candidates = [stop['place'] for stop in day['stops']
                      if not preference['family_friendly'] or stop['place']['family_friendly']]
        candidates += [place for place in all_places() if place['city'] == day['city']
                       and place['id'] not in used_elsewhere
                       and place['id'] not in {candidate['id'] for candidate in candidates}
                       and (not preference['family_friendly'] or place['family_friendly'])]
        allowance = {'relaxed': 240, 'balanced': 360, 'packed': 450}[state['pace']]
        allowance -= day['travel']['minutes'] if day.get('travel') else 0
        family_day = preference['family_friendly'] or state['family']
        if family_day:
            allowance -= max(45, family_rest)  # a visible rest allowance, not predicted transport
        chosen = next((place for place in candidates if place['visit_minutes'] <= allowance), None)
        day['stops'] = ([{'place': chosen, 'suggested_visit_minutes': chosen['visit_minutes'],
                          'matched': [], 'why': 'Family-friendly, single-activity day' if family_day else 'Single-activity day'}]
                        if chosen else [])
        day['estimated_activity_minutes'] = chosen['visit_minutes'] if chosen else 0
        day['rest_minutes'] = max(45, family_rest) if chosen and family_day else 0
        day['activity_ideas'] = [] if chosen else day.get('activity_ideas', [])
        if chosen:
            notes = ('One family-friendly visit with a rest period.', 'زيارة واحدة مناسبة للأطفال مع وقت راحة.') if family_day else (
                'One scheduled visit.', 'زيارة واحدة مجدولة.')
            day['note'] = notes[0] if lang == 'en' else notes[1]
    swimming = state.get('swimming_days', 0)
    if swimming:
        usable = [d for d in days if d['phase_kind'] == 'beach' and not d.get('travel')
                  and d['day'] not in state.get('day_overrides', {})]
        if len(usable) < swimming:
            raise ValueError('Not enough full coastal days after transfers and day edits')
        for day in usable[-swimming:]:
            day.update(stops=[], estimated_activity_minutes=0, rest_minutes=0, activity_ideas=[], swimming_day=True,
                       note=('Swimming / free beach day. Choose an accessible designated beach and confirm entry, child suitability and sea conditions with its operator. No booking is included.' if lang == 'en'
                             else 'يوم سباحة واسترخاء على البحر. اختر شاطئًا مخصصًا وأكد الدخول وملاءمته للأطفال وحالة البحر مع المشغّل. لا يوجد حجز ضمن الخطة.'))
    actual_ids = {s['place']['id'] for d in days for s in d['stops']}
    if not set(state.get('required_place_ids', [])) <= actual_ids:
        raise ValueError('A requested attraction conflicts with a day override')
    sources = []
    for day in days:
        for stop in day['stops']:
            place = stop['place']
            if place['id'] not in {item['id'] for item in sources}:
                sources.append({'id': place['id'], 'title': place['name'],
                                'title_ar': place['name_ar'], 'url': place['source_url']})
    young_children = any(age < 5 for age in state.get('traveler_profile', {}).get('children_ages', []))
    if young_children:
        warnings.append('For young children, plan shaded breaks and confirm age restrictions with operators.' if lang == 'en' else
                        'مع الأطفال الصغار، خصص فترات راحة في الظل وأكد قيود الأعمار مع مقدمي الأنشطة.')
        for day in days:
            if day['stops']:
                day['rest_minutes'] = max(day.get('rest_minutes', 0), 60)
    total_places = sum(len(day['stops']) for day in days)
    if state.get('accessibility_needs'):
        warnings.append(('Accessibility has NOT been verified at any attraction, entrance, transfer, or hotel. Confirm step-free routes and assistance with each operator before booking.' if lang == 'en' else
                         'إمكانية الوصول بالكراسي المتحركة غير متحقق منها للمعالم والمداخل والانتقالات والفنادق. يجب تأكيد الممرات والمساعدة مع كل جهة قبل الحجز.'))
    has_beach = any(phase['kind'] == 'beach' for phase in state['phases'])
    beach_note = ('Many beach days are intentionally free time, not a fabricated activity. ' if lang == 'en' else
                  'الأيام البحرية الحرة مقصودة وليست أنشطة مخترعة. ') if has_beach else ''
    disclaimer = ('Illustrative plan. ' + beach_note +
                  'No live prices, hotel/flight availability or schedules; cross-city travel is approximate. '
                  'Verify opening hours, routes and ticket prices independently.' if lang == 'en'
                  else 'خطة استرشادية؛ ' + beach_note + 'لا تتوفر أسعار أو حجوزات أو مواعيد حية، والانتقالات تقريبية؛ تحقق منها قبل الحجز.')
    allocations = {}
    for day in days:
        allocations[day['city']] = allocations.get(day['city'], 0) + 1
    return {'days': days, 'warnings': warnings, 'route': route, 'route_optimized': False,
            'traveler_profile': state.get('traveler_profile', {'adults': None, 'children_ages': [], 'food_preferences': []}),
            'family': state['family'], 'budget_usd': state.get('budget_usd'), 'budget_egp': state.get('budget_egp'),
            'total_travel_minutes': travel_minutes, 'total_places': total_places, 'pace': state['pace'],
            'accessibility_needs': bool(state.get('accessibility_needs', False)),
            'disclaimer': disclaimer, 'sources': sources, 'day_allocation': allocations}


def _with_verified_dialogue(request, message: str, response: dict) -> dict:
    """Let an available LLM *discuss* a validated plan without editing it."""
    if not response.get('itinerary') or not response.get('trip_state'):
        return response
    from .travel_dialogue import narrate_verified_trip
    narrative, mode = narrate_verified_trip(
        message, request.language, response['trip_state'],
        response['itinerary'], request.history
    )
    answer = narrative + '\n\n' + response['answer'] if narrative else response['answer']
    if not re.search(r'(?:هل الميزانية تشمل|does the budget include|does that budget include)', answer, re.I):
        available = {place['city'] for place in all_places()}
        answer += '\n\n' + _feedback_question(response['trip_state'], request.language, message, available)
    return {**response, 'answer': answer, 'mode': mode or response['mode']}


def _answer_travel_question(request, message):
    try:
        return answer_chat(request)
    except HTTPException as exc:
        if exc.status_code != 502:
            raise
        # Keep a sourced local answer available when the provider is down.
        from .guide import retrieve, offline_answer
        places = retrieve(message)
        sources = [dict(number=i, title=p['name'], title_ar=p['name_ar'],
                        city=p['city'], id=p['id'], url=p['source_url'])
                   for i, p in enumerate(places, 1)]
        warning = ('تعذّر الاتصال بالذكاء الاصطناعي؛ دي معلومات محلية محدودة وليست إجابة مولدة: '
                   if request.language == 'Arabic' else
                   'The AI service is temporarily unavailable. Showing limited local references, not an AI reply: ')
        return {'answer': warning + offline_answer(places, request.language),
                'sources': sources, 'mode': 'offline-fallback'}


def _consult_travel_core(request):
    # Egyptian colloquial requests often include shadda: خلّي / بدّل / زوّد.
    # Parse the normalized text but retain the original visitor turn and history
    # for any conversational answer or provider-native chat context.
    message = re.sub(r'[\u064b-\u065f\u0670]', '', request.message)
    effective_language = _reply_language(message, request.language)
    if effective_language != request.language:
        request = request.model_copy(update={'language': effective_language})
    lowered = message.lower()
    available = {p['city'] for p in all_places()}
    state = request.trip_state.model_dump() if request.trip_state else None
    cities = mentioned_cities(message, available)
    if (not state and required_places(message) and cities == ['Cairo'] and
            re.search(r'\bonly\s+(?:in\s+)?cairo\b|\bcairo\s+only\b|القاهرة\s*(?:فقط|بس)', lowered)):
        return {'answer': ('الأهرامات والمتحف المصري الكبير في الجيزة. هل تسمح بإضافة زيارة للجيزة إلى طلب القاهرة فقط؟ لم أضع خطة بعد.'
                           if request.language == 'Arabic' else
                           'The pyramids and Grand Egyptian Museum are in Giza. May the Cairo-only trip include a Giza visit? I have not generated a conflicting itinerary.'),
                'mode': 'needs-clarification', 'sources': [], 'trip_state': None, 'itinerary': None}
    if not state and not cities and total_days(message) is not None and request.history:
        previous_assistant = next((turn.content for turn in reversed(request.history)
                                   if turn.role == 'assistant'), '')
        previous_user = next((turn.content for turn in reversed(request.history)
                              if turn.role == 'user'), '')
        asked_for_duration = re.search(
            r'كم يوم ستقضي|كم يوم|كام يوم|how many days will you spend|combien de jours',
            previous_assistant, re.I)
        previous_preferences = wants_history(previous_user) and wants_beach(previous_user)
        if (asked_for_duration and total_days(previous_user) is None and
                (mentioned_cities(previous_user, available) or previous_preferences)):
            # Complete the visitor's own previous request with their short answer.
            message = previous_user + ' ' + message
            lowered = message.lower()
            cities = mentioned_cities(message, available)
    if not state and not cities and total_days(message) is None and request.history:
        choice = re.fullmatch(r'\s*(?:الاختيار\s*)?(الأول|الاول|الثاني)|\s*(?:first|second)(?:\s+option)?|\s*option\s*[12]|\s*(?:premier|première|deuxième)(?:\s+choix)?', lowered.strip(' .!?؟'))
        if choice:
            previous_assistant = next((turn.content for turn in reversed(request.history) if turn.role == 'assistant'), '')
            previous_user = next((turn.content for turn in reversed(request.history) if turn.role == 'user'), '')
            offered = (('القاهرة والأقصر' in previous_assistant and 'القاهرة والغردقة' in previous_assistant) or
                       ('Cairo and Luxor for history' in previous_assistant and
                        'Cairo and Hurghada for history and the sea' in previous_assistant) or
                       ('Le Caire et Louxor' in previous_assistant and 'Le Caire et Hurghada' in previous_assistant))
            duration = total_days(previous_user)
            if offered and duration is not None and 1 <= duration <= 30 and not mentioned_cities(previous_user, available):
                first = bool(re.search(r'الأول|الاول|first|premier|première|1', choice.group(0)))
                chosen = 'القاهرة والأقصر' if first else 'القاهرة والغردقة'
                message = previous_user + ' ' + chosen
                lowered = message.lower()
                cities = mentioned_cities(message, available)
    if not state and cities and total_days(message) is None and request.history:
        previous_assistant = next((turn.content for turn in reversed(request.history) if turn.role == 'assistant'), '')
        previous_user = next((turn.content for turn in reversed(request.history) if turn.role == 'user'), '')
        if (('Which cities would you like to include?' in previous_assistant or
             'تحب تزور أنهي مدن؟' in previous_assistant or
             'Quelles villes souhaitez-vous visiter ?' in previous_assistant)
                and total_days(previous_user) is not None and not mentioned_cities(previous_user, available)):
            # The visitor is answering our own city question. Carry forward
            # only their last duration/family turn, never the assistant text.
            message = re.sub(r'[ً-ٰٟ]', '', previous_user) + ' ' + message
            lowered = message.lower()
            cities = mentioned_cities(message, available)
    # Never silently substitute unsupported destinations with Cairo.
    unsupported = sorted(set(_explicit_non_egypt_destination(message)) |
                         {canonical for alias, canonical in _CITY_ALIASES.items()
                          if canonical not in available and re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', lowered)})
    # A plain tourism question such as 'أريد زيارة الأهرامات' is not a request for a multi-day itinerary.
    two_day_city_stay = bool(not state and len(cities) == 1 and
                             re.search(r'(?<!\w)(?:يومين|يومان)(?!\w)', lowered))
    plan_words = (total_days(message) is not None or two_day_city_stay or bool(_explicit_city_allocations(message, available))
                  or any(x in lowered for x in ('plan', 'itinerary', 'trip', 'holiday', 'برنامج', 'رحلة', 'خطط', 'خطة', 'خطه', 'تخطيط', 'voyage')))
    from .conversation_router import payment_sensitive, unsafe_dive_request
    if (payment_sensitive(message) or unsafe_dive_request(message) or
        re.search(r'(?:chest pain|medical emergency|can.t breathe|ألم الصدر|الم الصدر|بيهددني|تهددني|unsafe driver|driver threatens)', lowered)):
        from .conversation_router import special_reply
        safety = special_reply(message, request.language, request.history)
        if safety:
            return {**safety, 'itinerary': None, 'trip_state': state}
    if (review_reply := _trip_review_reply(request, message, state)) is not None:
        return review_reply
    if state:
        if (day_increase := _city_increase_followup(request, message, state, available)) is not None:
            return day_increase
        if (reset_day := _requested_day_reset(message)) is not None:
            arabic = request.language == 'Arabic'
            if not 1 <= reset_day <= state['days']:
                return _explain_day(state, reset_day, request.language)
            if reset_day not in state.get('day_overrides', {}):
                return {'answer': (f'اليوم {reset_day} ما عليهوش تعديل منفصل. برنامجك زي ما هو.' if arabic else
                                   f'Day {reset_day} has no individual changes to reset. Your itinerary is unchanged.'),
                        'mode': 'local-assistant', 'sources': [], 'trip_state': state, 'itinerary': None}
            try:
                updated, itinerary = _preview_day_edit(state, reset_day, None, 'ar' if arabic else 'en')
            except ValueError:
                return _day_edit_conflict(state, reset_day, request.language)
            return {'answer': (f'رجّعت اليوم {reset_day} لخطته الأصلية وحافظت على باقي الأيام.' if arabic else
                               f'I restored Day {reset_day} to its original plan and kept the other days.'),
                    'mode': 'local-planner', 'sources': itinerary['sources'], 'trip_state': updated, 'itinerary': itinerary}
        planned_cities = {c for phase in state['phases'] for c in phase['cities']}
        accommodation_question = bool(re.search(r'\bhotels?\b|\brestaurants?\b|فندق|فنادق|مطعم|مطاعم', lowered))
        constraint_edit = bool(re.search(r'\b(?:add|include|visit|want|missed|forgot|fix|replace|swap)\b|ضيف|أضف|اضف|نزور|زور|عايز|أريد|اريد|نسيت|فاتك', lowered))
        missing_giza = constraint_edit and not accommodation_question and required_places(message) and 'Giza' not in planned_cities
        missing_swimming = constraint_edit and not accommodation_question and swimming_days(message) > state.get('swimming_days', 0)
        if missing_giza or missing_swimming:
            answer = ('فهمت طلب الأهرامات أو أيام السباحة. الأهرامات في الجيزة، والسباحة تحتاج وجهة ساحلية. '
                      'قبل تغيير توزيع رحلتك: أي أيام تريد نقلها، وما الوجهة الساحلية المفضلة؟ أم تريد زيادة إجمالي الرحلة؟ لم أغيّر الخطة بعد.'
                      if request.language == 'Arabic' else
                      'I noted the pyramids / swimming request. The pyramids are in Giza and swimming needs a coastal destination. '
                      'Before changing your trip allocation, which days should move and which beach destination do you prefer, or should the total trip grow? Your trip is unchanged.')
            return {'answer': answer, 'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
        if not accommodation_question and (rest_only(message) or late_arrival(message)):
            day = _day_number(message) or (1 if late_arrival(message) else None)
            if day is None or not 1 <= day <= state['days']:
                return {'answer': ('حدد رقم اليوم المطلوب للراحة؛ الخطة لم تتغير.' if request.language == 'Arabic' else
                                   'Which existing day should be rest only? Your trip is unchanged.'),
                        'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
            try:
                updated, itinerary = _preview_day_edit(
                    state, day, {'max_stops': 0, 'family_friendly': state['family']},
                    'ar' if request.language == 'Arabic' else 'en',
                )
            except ValueError:
                return _day_edit_conflict(state, day, request.language)
            return {'answer': (f'عدّلت اليوم {day} ليكون وصولًا أو راحة فقط بلا زيارات، مع الحفاظ على بقية الأيام والمدن.' if request.language == 'Arabic' else
                               f'I changed Day {day} to arrival / rest only with no sightseeing. Other days and cities are unchanged.'),
                    'mode': 'local-planner', 'sources': itinerary['sources'], 'trip_state': updated, 'itinerary': itinerary}
    if state and (edited_day := _single_activity_day_edit(message)) is not None:
        if not 1 <= edited_day <= state['days']:
            return {'answer': (f'الرحلة {state["days"]} أيام؛ اليوم {edited_day} خارجها. لم أغيّر الخطة.'
                               if request.language == 'Arabic' else
                               f'The trip has {state["days"]} days. Day {edited_day} is outside it; no change was made.'),
                    'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
        family_day = bool(re.search(r'اطفال|أطفال|طفل|عائلي|kids?|children|family|child', lowered))
        try:
            updated, itinerary = _preview_day_edit(
                state, edited_day, {'max_stops': 1, 'family_friendly': family_day},
                'ar' if request.language == 'Arabic' else 'en',
            )
        except ValueError:
            return _day_edit_conflict(state, edited_day, request.language)
        edited = itinerary['days'][edited_day - 1]
        if not edited['stops']:
            return {'answer': ('مش لاقي نشاطًا مناسبًا يمكن إضافته لليوم ده مع وقت الانتقال والراحة؛ الخطة كما هي.'
                               if request.language == 'Arabic' else
                               'No suitable visit fits this day with its transfer and rest time; the trip is unchanged.'),
                    'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
        place = edited['stops'][0]['place']
        answer = _single_activity_answer(edited_day, place, family_day, request.language)
        return {'answer': answer, 'mode': 'local-planner', 'sources': itinerary['sources'],
                'trip_state': updated, 'itinerary': itinerary}
    if state and (requested_day := _requested_day(message)) is not None:
        return _explain_day(state, requested_day, request.language)
    if state and re.fullmatch(r'\s*(?:تمام|موافق|ماشي|حلو|كويس|ok|okay|looks good|sounds good|yes)[.!؟\s]*', lowered):
        answer = ('تمام، الخطة الحالية زي ما هي. لو عندك رأي في الأنشطة أو وتيرة السفر، قولّي وأنا أعدّلها مع الحفاظ على الأيام والمدن.'
                  if request.language == 'Arabic' else
                  'D’accord, je garde votre itinéraire actuel. Dites-moi si vous voulez modifier les activités ou le rythme.'
                  if request.language == 'French' else
                  'Sounds good. I kept your itinerary unchanged. Tell me if you want to adjust the activities or pace.')
        return {'answer': answer, 'mode': 'local-assistant', 'sources': [], 'trip_state': state, 'itinerary': None}
    if state and re.fullmatch(r'\s*(?:مش عاجبني|ما عجبنيش|مش مناسب|i don.t like it|not what i want|not happy with it)[.!؟\s]*', lowered):
        answer = ('فاهمك. إيه اللي تحب نغيّره: المدن، توزيع الأيام، نوع الأنشطة، ولا وتيرة الرحلة؟ هحافظ على الخطة الحالية لحد ما تحدد.'
                  if request.language == 'Arabic' else
                  'I understand. Which part should change: cities, day split, activities, or travel pace? Your current trip is unchanged.')
        return {'answer': answer, 'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
    if (state and not re.search(r'\b(?:extend|increase|move|transfer|replace|swap)\b|زود|زيد|انقل|بدل|غير|غيّر', lowered)
            and re.search(r'\b(?:prefer|want|more)\b[^.!?]{0,25}\b(?:beach|sea)\b|(?:أحب|احب|عايز|أفضل|افضل)[^.!؟]{0,20}بحر|بحر\s+(?:أكتر|اكثر)', lowered)):
        beach_days = sum(phase['days'] for phase in state['phases'] if phase['kind'] == 'beach')
        if request.language == 'Arabic':
            answer = (f'في خطتك الحالية {beach_days} أيام بحر. تحب تزود إجمالي الرحلة، ولا تنقل أيامًا من مدينة محددة؟ '
                      'قلّي عدد الأيام والمدينة البحرية اللي تفضلها.' if beach_days else
                      'أقترح الغردقة أو شرم الشيخ للبحر. كام يوم تحب تخصص لها؟ '
                      'وهتزود إجمالي الرحلة ولا تنقل الأيام من مدينة محددة؟')
        else:
            answer = (f'Your current trip has {beach_days} beach days. Would you extend the total trip or move days from a named city? '
                      'Tell me the number of days and your preferred coastal city.' if beach_days else
                      'I suggest Hurghada or Sharm El Sheikh for the sea. How many days would you like there, '
                      'and should the total trip grow or should they come from a named city?')
        return {'answer': answer, 'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
    if state and cities and not _interest_edit(state, message, available) and re.search(
            r'(?:prefer|focus on|أفضل|افضل|أحب|احب|بحب|عايز|أريد|اريد)[^.!؟]{0,45}'
            r'(?:museums?|markets?|food|history|متاحف|المتاحف|أسواق|اسواق|الأكل|الاكل|آثار|اثار)', lowered):
        shared = next((phase['cities'] for phase in state['phases']
                       if len(phase['cities']) > 1 and any(city in phase['cities'] for city in cities)), None)
        if shared:
            names = ' و'.join(CITY_AR.get(city, city) for city in shared) if request.language == 'Arabic' else ' and '.join(shared)
            answer = (f'{names} في جزء واحد من الخطة. لو عايز التفضيل عليهما معًا، قل: «أفضل المتاحف في الأيام التاريخية». لم أغيّر الأنشطة بعد.'
                      if request.language == 'Arabic' else
                      f'{names} share one itinerary segment. To apply the preference to both, say: "I prefer museums in the historic cities." I have not changed any stops yet.')
            return {'answer': answer, 'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
    arrival_intro = re.search(
        r"^\s*(?:i(?:'m| am|'ll| will)?\s+)?"
        r'(?:coming|traveling|travelling|going)\s+to\s+egypt\b|'
        r"^\s*(?:i(?:'m| am|'ll| will)?\s+)?visiting\s+egypt\b|"
        r'^\s*(?:(?:انا|أنا)\s+)?(?:جاي|جاى|هزور|بزور|مسافر)\s+(?:على\s+)?مصر\b',
        lowered,
    )
    if not state and not cities and total_days(message) is None and arrival_intro:
        answer = (
            'أهلًا بيك في مصر! هتقعد كام يوم، ومين مسافر معاك، وأنهي مدن أو أماكن تحب تزورها؟ '
            'أقدر أجهز لك خطة بعد ما تحدد التفاصيل دي.'
            if request.language == 'Arabic' else
            'Bienvenue en Égypte ! Combien de jours restez-vous, avec qui voyagez-vous et quelles villes '
            'souhaitez-vous visiter ? Je pourrai préparer un itinéraire avec ces précisions.'
            if request.language == 'French' else
            'Welcome to Egypt! How many days are you staying, who is traveling with you, '
            'and which cities or places would you like to visit? I can build a trip once you tell me.'
        )
        return {'answer': answer, 'mode': 'needs-clarification', 'sources': [],
                'trip_state': None, 'itinerary': None}
    if (not state and not cities and total_days(message) is None and
            wants_history(message) and wants_beach(message) and
            re.search(r'عايز|عاوز|نفسي|أريد|اريد|رحلة|سفر|خطط|'
                      r'\b(?:plan|trip|travel|want|visit|voyage|voudrais)\b', lowered)):
        answer = (
            'أقترح القاهرة للآثار والغردقة للبحر كبداية، ونقدر نخلي الزيارات أخف لو معاك أطفال. '
            'كام يوم هتقضيهم في مصر؟ بعد ما تقولي المدة هوزع الأيام وأعرض عليك خطة قابلة للتعديل.'
            if request.language == 'Arabic' else
            'Je propose Le Caire pour l’histoire et Hurghada pour la mer. '
            'Nous pouvons alléger les journées avec des enfants. Combien de jours passerez-vous en Égypte ? '
            'Je préparerai ensuite un itinéraire modifiable.'
            if request.language == 'French' else
            'I suggest Cairo for history and Hurghada for the sea as a starting route. '
            'We can keep the days lighter for children. How many days will you spend in Egypt? '
            'I will then show you an editable itinerary.'
        )
        return {'answer': answer, 'mode': 'needs-clarification', 'sources': [],
                'trip_state': None, 'itinerary': None}
    if (not state and not cities and not unsupported and
            (duration := total_days(message)) is not None and 1 <= duration <= 30 and
            not (wants_history(message) or wants_beach(message)) and
            not re.search(r'\b(?:plan|itinerary|trip|holiday|voyage|suggest|recommend|propose)\b|'
                          r'خطط|اعمل\s+(?:رحلة|برنامج)|برنامج|خطة|رحلة|اقترح|اقتراح', lowered)):
        return {'answer': _route_choices(duration, request.language), 'mode': 'needs-clarification', 'sources': [],
                'trip_state': None, 'itinerary': None}
    generic_duration = total_days(message)
    if (not state and not cities and not unsupported and generic_duration is not None and
            1 <= generic_duration <= 20 and not wants_history(message) and not wants_beach(message) and
            not re.search(r'عائلي|عائلية|زوجتي|طفل(?:ين|ان)|أطفال|اطفال|family|kids?|children', lowered) and
            re.search(r'\b(?:plan|itinerary|trip|holiday|voyage)\b|خطط|رحلة|برنامج|خطة|خطه', lowered)):
        return {'answer': _route_choices(generic_duration, request.language),
                'mode': 'needs-clarification', 'sources': [], 'trip_state': None, 'itinerary': None}
    # A traveler can ask about a hotel or airport while an itinerary is open.
    # Such questions must NOT be treated as mutations simply because they
    # mention children, a budget, or possessive words like "معايا".
    service_question = bool(re.search(
        r'(?:فنادق|فندق|إقامة|اقامة|مطار|مواصلات|تاكسي|مطعم|مطاعم|'
        r'\bhotels?\b|\bairports?\b|\brestaurants?\b|'
        r'\btransport\b|\btaxi\b|\btransfer\b)', lowered))
    explicit_edit = (any(x in lowered for x in _EDIT if x not in ('معايا', 'budget', 'ميزانيتي'))
                     or bool(state and re.search(r'\b(?:increase|extend)\b[^\n.!?]{0,55}?\d{1,2}\s*days?\b', lowered)))
    edit_words = explicit_edit
    # References to a stay length in a hotel query do not imply a new trip.
    if service_question and not explicit_edit and not re.search(
        r'(?:خطط|برنامج|خطة|خطه|اعمل رحلة|itinerary|plan (?:my|the|a) trip)', lowered):
        plan_words = False
    mode = 'local-planner'
    hint: dict[str, Any] = {}
    provider = os.getenv('AI_PROVIDER', 'auto').strip().lower()
    use_openai = (provider == 'openai' or (provider == 'auto' and not gemini_key())) and bool(openai_key())
    use_gemini = provider in ('auto', 'gemini') and bool(gemini_key())
    # The server already understands a named-city plan and a simple preference
    # reply. Asking Gemini to extract those again doubles latency and uses a
    # second free-tier request before the actual conversational reply.
    complex_edit = bool(re.search(
        r'\b(?:move|transfer|replace|swap|add|extend|increase|remove)\b|'
        r'زود|زيد|ضيف|اضف|أضف|انقل|بدل|استبدل|غير|غيّر|احذف|شيل', lowered))
    locally_understood = bool(
        (not state and cities and total_days(message) is not None) or
        (state and not cities and total_days(message) is None and not complex_edit and
         (_interest_edit(state, message, available) or _pace_edit(state, message, available)))
    )
    if (use_openai or use_gemini) and (state or plan_words) and not (use_gemini and locally_understood):
        try:
            if use_openai:
                hint = _extract_gemini(message, state, available, provider='openai')
                mode = 'openai-intent+local-planner'
            else:
                hint = _extract_gemini(message, state, available)
                mode = 'gemini-intent+local-planner' 
        except Exception:
            # Plan can still be created locally, without consuming further requests.
            mode = 'local-planner'
    action = hint.get('action', '')
    # A follow-up stating only a budget or the new duration is also an edit.
    budget_value, _ = _budget_egp(message)
    budget_usd_value = _budget_usd(message)
    declared_total = bool(re.search(
        r'(?:whole\s+trip|entire\s+trip|total\s+(?:trip\s+)?duration|'
        r'الرحلة\s*(?:كلها|كاملة|بكاملها)?|مدة\s+الرحلة)', lowered))
    family_update = bool(re.search(
        r'(?:with (?:two|2) (?:kids|children)|(?:مع |عندي |معايا )?(?:طفلين|طفلان)|'
        r'عيلة|عائلة|family|kids?|children)', lowered))
    is_edit = bool(state and (edit_words or
                           _lighter_city_request(message, state, available) or
                           _interest_edit(state, message, available) or _pace_edit(state, message, available) or
                           ((budget_value is not None or budget_usd_value is not None or family_update) and not service_question) or
                           (not service_question and total_days(message) is not None and
                            (declared_total or any(k in lowered for k in
                             ('to ', 'إلى', 'الى', 'خلي', 'خليه', 'make ', 'set '))))))
    do_plan = plan_words or action == 'plan' or is_edit
    # A colloquial mixed day/evening sightseeing edit may lack an explicit
    # total-day number. Discuss a useful example, but never silently change
    # an existing itinerary's total or take a day from another city.
    if state and is_edit:
        from .guide import local_cairo_day_reply
        local_idea = local_cairo_day_reply(message, request.language)
        if local_idea:
            question = (
                'ما عدّلتش رحلتك لسه: تحب نزود يوم على إجمالي الرحلة، '
                'ولا ننقل يوم من مدينة تانية للقاهرة؟'
                if request.language == 'Arabic' else
                'Je n\'ai pas modifié votre voyage. Souhaitez-vous ajouter '
                'un jour au total ou le déplacer depuis une autre ville ?'
                if request.language == 'French' else
                'I have not changed your trip. Should I add a day to the total '
                'or move one from another city?'
            )
            return {
                **local_idea,
                'answer': local_idea['answer'] + '\n\n' + question,
                'mode': 'needs-clarification',
                'trip_state': state,
                'itinerary': None,
            }
    # Nights and sightseeing days are different units. A hotel stay described
    # only in nights must not be silently converted into an equal day count;
    # ask the traveler for the actual itinerary duration first.
    night_only = (bool(re.search(r'\b(?:night|nights|nuit|nuits)\b|(?:ليالٍ|ليالي|ليلة|ليلتين)', lowered))
                  and not bool(re.search(r'\b(?:day|days|jour|jours)\b|(?:يوم|أيام|ايام)', lowered)))
    if do_plan and night_only:
        answer = (
            'ذكرت عدد الليالي فقط. عدد الليالي مش بالضرورة يساوي أيام الزيارة؛ '
            'قولّي إجمالي أيام الرحلة وتوزيع الأيام على المدن عشان ما أغيّرش حجوزاتك بالخطأ.'
            if request.language == 'Arabic' else
            'Vous avez indiqué des nuits, pas le nombre exact de jours de visite. '
            'Précisez les jours et leur répartition avant de planifier.'
            if request.language == 'French' else
            'You specified nights, which do not always equal sightseeing days. '
            'Please confirm your trip days and the city-day allocation before I create or edit the itinerary.'
        )
        return {'answer': answer, 'mode': 'needs-clarification', 'sources': [],
                'trip_state': state, 'itinerary': None}
    if unsupported and do_plan:
        name = ', '.join(unsupported)
        return {'answer': (f'الوجهة {name} مش متاحة حاليًا في مخطط الرحلات الموثق. مش هغيّرها للقاهرة بدون موافقتك. تحب نخطط لوجهة مدعومة أو ننتظر إضافة بياناتها؟'
                           if request.language == 'Arabic' else
                           f'{name} is not yet supported by our verified trip planner. I will not silently substitute Cairo or another city. Would you like to choose a supported destination?'),
                'mode': 'unsupported-destination', 'sources': [], 'trip_state': state, 'itinerary': None}
    # An edit command needs an existing itinerary. In a fresh conversation,
    # "add a day to Cairo" must not turn into a new one-day Cairo trip or a
    # generic catalogue answer about Cairo.
    no_trip_day_edit = bool(not state and re.search(
        r'(?:\b(?:add|increase|extend|move|transfer)\b|زود|زيد|مدد|ضيف|اضف|أضف|انقل)'
        r'[^\n.!؟]{0,75}?(?:\d{1,2}\s*(?:days?|يوم|أيام|ايام)|يوم(?:ين|ان)?(?:\s+واحد)?|one(?:\s+more)?\s+day|two(?:\s+more)?\s+days|an?\s+extra\s+day)',
        lowered, flags=re.I))
    no_trip_city_edit = bool(not state and cities and re.search(
        r'(?<!\w)(?:بدل|استبدل|غير|غيّر|احذف|شيل|replace|swap|switch|remove)\s+',
        lowered, flags=re.I))
    if no_trip_day_edit or no_trip_city_edit:
        return {'answer': (
            'لسه ما عنديش رحلة أعدّلها. قولّي إجمالي أيام الرحلة والمدن اللي عايز تزورها، '
            'وبعد ما أجهزها أقدر أزود أيام مدينة من غير ما أغيّر باقي المدن.'
            if request.language == 'Arabic' else
            'I do not have an itinerary to edit yet. Tell me the total trip length and cities first; '
            'then I can add days to one city without changing the others.'),
                'mode': 'needs-clarification', 'sources': [], 'trip_state': None, 'itinerary': None}
    if not do_plan:
        result = _answer_travel_question(request, message)
        if state and result.get('mode') == 'offline-preview' and not result.get('sources'):
            # The catalogue has no match, but the structured itinerary is
            # authoritative context. Acknowledge it rather than asking again
            # for a duration the visitor has already supplied.
            allocation = []
            for phase in state['phases']:
                if len(phase['cities']) == 1:
                    city = phase['cities'][0]
                    name = CITY_AR.get(city, city) if request.language == 'Arabic' else city
                    allocation.append(f"{phase['days']} {name}" if request.language == 'Arabic'
                                      else f"{phase['days']} days {name}")
            if request.language == 'Arabic':
                result['answer'] = (
                    f"رحلتك الحالية {state['days']} أيام"
                    + (f" ({'، '.join(allocation)})" if allocation else '')
                    + ". تحب أساعدك تختار نشاط، أو تعدّل مدينة أو يوم، أو نراجع وتيرة الرحلة؟ "
                      "لو تقصد سؤالًا مختلفًا، وضّحه لي."
                )
            else:
                result['answer'] = (
                    f"Your current trip is {state['days']} days"
                    + (f" ({', '.join(allocation)})" if allocation else '')
                    + ". Would you like to choose an activity, edit a city or day, or review the pace? "
                      "If you meant something else, tell me a little more."
                )
        return {**result, 'itinerary': None, 'trip_state': state}

    if is_edit:
        reallocated = _full_reallocation(state, message, available)
        if reallocated is not None:
            # A full city/day allocation is a new, validated plan; all user-specified
            # durations and city order are preserved rather than phase-edited.
            try:
                checked = TripState.model_validate(reallocated)
                itinerary = _make_plan(checked.model_dump(), 'ar' if request.language == 'Arabic' else 'en')
            except (ValueError, KeyError):
                return {'answer': 'التوزيع المطلوب غير قابل للتنفيذ بهذه القيود.' if request.language == 'Arabic' else 'Those trip constraints are not supported.',
                        'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
            parts = [f"{p.days} — {', '.join(CITY_AR.get(c, c) for c in p.cities)}" if request.language == 'Arabic' else
                     f"{p.days} days — {', '.join(p.cities)}" for p in checked.phases]
            answer = ('عدلت توزيع الرحلة بناءً على الأيام والمدن التي حددتها. التعديل في هذه الجلسة فقط؛ استخدم حفظ الرحلة لتسجيله في حسابك.\n' if request.language == 'Arabic' else
                      'I rebuilt the itinerary using your exact city-day allocation. This is only in your current session until you save it to your account.\n') + '\n'.join(parts)
            if _budget_usd(message) is not None:
                answer += (f'\nسجّلت ميزانيتك: {checked.budget_usd:,} دولار. الخطة استرشادية ولا تؤكد تكلفة الإقامة والنقل.' if request.language == 'Arabic' else
                           f'\nBudget noted: USD {checked.budget_usd:,}. This itinerary does not verify hotel or transfer costs.')
            return _with_verified_dialogue(request, message, {'answer': answer, 'mode': 'local-planner', 'sources': itinerary.get('sources', []),
                    'trip_state': checked.model_dump(), 'itinerary': itinerary})
        extension_amount = _relative_trip_extension(message)
        if extension_amount is not None:
            extension_city = _extension_city_from_context(request, message, state, available)
            extended = _apply_relative_extension(state, extension_amount, extension_city)
            if extended is None:
                answer = (
                    'فهمت إنك تريد زيادة إجمالي مدة الرحلة من غير تقليل أي مدينة. '
                    'حدّد المدينة التي تريد إضافة اليوم لها؛ لم أغيّر الرحلة بعد.'
                    if request.language == 'Arabic' else
                    'I understand that you want to extend the total trip without reducing any city. '
                    'Please name the city that should receive the extra day; the trip is unchanged.'
                )
                return {'answer': answer, 'mode': 'needs-clarification', 'sources': [],
                        'trip_state': state, 'itinerary': None}
            checked = TripState.model_validate(extended)
            itinerary = _make_plan(checked.model_dump(), 'ar' if request.language == 'Arabic' else 'en')
            answer = _extended_trip_answer(extension_amount, checked.days, extension_city, request.language == 'Arabic')
            return _with_verified_dialogue(request, message, {
                'answer': answer, 'mode': 'local-planner', 'sources': itinerary.get('sources', []),
                'trip_state': checked.model_dump(), 'itinerary': itinerary})
        transfer = _explicit_day_transfer(state, message, available)
        # A request to 'add 3 days in Cairo' is NOT a request to set Cairo to
        # 3 days. It also does not say whether to lengthen the whole holiday
        # or transfer 3 days from another city. Do not silently overwrite the
        # destination's existing allocation or move days in the wrong direction.
        # A fully specified city-to-city transfer is handled above.
        ambiguous_city_increase = re.search(
            r'(?:\b(?:add|increase|extend)\b|(?:ن)?زود|زيد|ضيف|أضف|اضف)'
            r'[^\n.!؟]{0,55}?(?:\b\d{1,2}\s*(?:days?|يوم|أيام|ايام)\b|'
            r'\b(?:a|an|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:(?:more|extra)\s+)?days?\b|'
            r'\b(?:another|extra)\s+day\b|\b(?:يومين|يومان|يوم)\b)',
            _digits(message).lower(), flags=re.I)
        if transfer is None and ambiguous_city_increase and not service_question:
            return {
                'answer': _CITY_INCREASE_QUESTION.get(request.language, _CITY_INCREASE_QUESTION['English']),
                'mode': 'needs-clarification', 'sources': [],
                'trip_state': state, 'itinerary': None,
            }
        # If a visitor assigns a duration to a destination absent from the
        # current trip, do not silently apply that amount to another beach/land
        # phase. Require an explicit transfer or replacement instead.
        current_cities = {city for phase in state['phases'] for city in phase['cities']}
        new_cities = set(cities) - current_cities
        old_city, new_city = _explicit_replacement(message, state, available)
        has_city_duration = (_explicit_phase_days(message, 'beach') is not None or
                             _explicit_phase_days(message, 'culture') is not None)
        if (transfer is None and new_cities and has_city_duration and
                not (old_city and new_city)):
            return {'answer': ('المدينة المذكورة مش موجودة في رحلتك الحالية. مش هغيّر توزيع الأيام '
                               'على مدينة تانية من غير موافقتك. حدّد من أي مدينة ننقل الأيام '
                               'وإلى أي مدينة، أو اطلب إعادة تخطيط الرحلة.'
                               if request.language == 'Arabic' else
                               'The city with the requested days is not in your current itinerary. '
                               'No allocation was changed. Specify which city should lose days '
                               'and which should gain them, or request a new itinerary.'),
                    'mode': 'needs-clarification', 'sources': [],
                    'trip_state': state, 'itinerary': None}
        # Reject an entire mixed request rather than partially applying a budget
        # while silently ignoring an ambiguous destination change, or multiplying
        # an ambiguous "15000 thousand EGP" amount.
        _, ambiguous_budget_edit = _budget_egp(message)
        swap_requested = bool(re.search(
            r'(?:\b(?:replace|swap|switch|substitute)\b|بدل|استبدل|غيّر|غير)\s+', lowered))
        unimplemented_removal = bool(re.search(r'(?:\bremove\b|احذف|شيل)\s+', lowered))
        if ambiguous_budget_edit or (swap_requested and transfer is None and _explicit_replacement(message, state, available) == (None, None)) or (unimplemented_removal and transfer is None):
            clarification = ('الطلب فيه مبلغ غير واضح أو تغيير وجهة محتاج تحديد أدق. لم أعدل أي جزء من رحلتك. '
                             'اذكر المبلغ الصحيح أو قل: بدل الغردقة بشرم الشيخ.'
                             if request.language == 'Arabic' else
                             'Your budget or destination change is ambiguous or unsupported. No part of your trip was changed. '
                             'Specify the exact amount or say: Replace Hurghada with Sharm El Sheikh.')
            return {'answer': clarification, 'mode': 'needs-clarification', 'sources': [],
                    'trip_state': state, 'itinerary': None}
        # Exact city-to-city day transfers have their own deterministic guard.
        updated = transfer if transfer is not None else _apply_edit(state, message, cities, available)
        # Transaction guard: never return a new itinerary if a model or rule
        # silently rewrites unrelated trip fields or crosses phase categories.
        transition_error = None if transfer is not None else _transition_error(state, updated, message, available)
        if transition_error:
            coastal_issue = transition_error == 'destination is incompatible with the beach phase'
            if request.language == 'Arabic':
                explanation = ('وجهة الجزء البحري لازم تكون مناسبة لنوع الرحلة. ' if coastal_issue
                               else 'التعديل هينتج خطة غير متسقة أو هيغيّر بيانات ما طلبتش تغييرها. ')
                answer = explanation + 'مغيرتش أي جزء من رحلتك. وضّح التعديل المطلوب، أو اطلب إعادة تخطيط الجزء ده.'
            else:
                explanation = ('The replacement does not fit the beach segment. ' if coastal_issue
                               else 'The requested edit would make the trip inconsistent or change unrequested fields. ')
                answer = explanation + 'Your original trip was preserved. Please clarify or ask to re-plan that segment.'
            return {'answer': answer, 'mode': 'needs-clarification', 'sources': [],
                    'trip_state': state, 'itinerary': None}
        if updated == state:
            if _lighter_city_request(message, state, available):
                return {'answer': ('أيام المدينة دي بالفعل أخف، ولم أغيّر مدة الرحلة أو باقي المدن.'
                                   if request.language == 'Arabic' else
                                   'Those city days are already lighter. The trip length and other cities are unchanged.'),
                        'mode': 'local-assistant', 'sources': [], 'trip_state': state, 'itinerary': None}
            return {'answer': 'لم أتمكن من فهم التعديل. قل مثلاً: بدل الغردقة بشرم الشيخ، أو زود يوم للأقصر.'
                    if request.language == 'Arabic' else
                    'I could not identify a supported change. Try: Replace Hurghada with Sharm El Sheikh, or extend the whole trip by one day in Luxor.',
                    'mode': mode, 'sources': [], 'trip_state': state, 'itinerary': None}
    elif state and action != 'plan':
        updated = state
    else:
        days = total_days(message)
        if days is None and two_day_city_stay:
            days = 2
        explicit_city_days = _explicit_city_allocations(message, available)
        # If all cities have an explicit number of days, do not let generic
        # attraction-density scoring rewrite the visitor's allocations.
        if explicit_city_days:
            explicitly_allocated = sum(count for _, count in explicit_city_days)
            declared_total = _declared_overall_duration(message)
            if (len(explicit_city_days) > 5 or explicitly_allocated > 30 or
                    (declared_total is not None and explicitly_allocated != declared_total)):
                return {'answer': ('مجموع أيام المدن لا يساوي مدة الرحلة المذكورة، أو يتجاوز حدود المخطط. رجاءً وضّح توزيع الأيام.'
                          if request.language == 'Arabic' else
                          'The named city-day allocations conflict with the stated total or exceed this planner limit. Please clarify the days.'),
                        'mode': 'needs-clarification', 'sources': [], 'trip_state': state, 'itinerary': None}
            days = explicitly_allocated
        if days is None and isinstance(hint.get('days'), int) and not isinstance(hint.get('days'), bool):
            days = hint['days']
        if not days:
            return {'answer': 'كم يوم ستقضي في مصر؟' if request.language == 'Arabic' else 'How many days will you spend in Egypt?',
                    'mode': mode, 'sources': [], 'trip_state': state, 'itinerary': None}
        if not 1 <= days <= 30:
            return {'answer': 'النسخة الحالية تدعم رحلات من 1 إلى 30 يومًا.' if request.language == 'Arabic' else 'This version supports trips between 1 and 30 days.',
                    'mode': mode, 'sources': [], 'trip_state': state, 'itinerary': None}
        history = wants_history(message) or hint.get('history') is True
        beach = wants_beach(message) or hint.get('beach') is True or any(c in ('Hurghada', 'Sharm El Sheikh', 'Dahab') for c in cities)
        requested = [x for x in (hint.get('city_preferences') or []) if x in available] if isinstance(hint.get('city_preferences'), list) else []
        budget_egp, ambiguous_budget = _budget_egp(message)
        # An open-ended, long Egypt trip should showcase the country, not default
        # to 30 days in Cairo. User-named cities always take precedence; these
        # are clearly described as a provisional suggestion, not a constraint.
        inferred_cities = cities or requested
        suggested_cities = False
        if not inferred_cities and days >= 21 and not (history or beach):
            inferred_cities = [city for city in
                               ('Cairo', 'Giza', 'Alexandria', 'Luxor', 'Aswan', 'Hurghada')
                               if city in available]
            suggested_cities = True
        updated = _standard_state(days, history, beach, inferred_cities, message, budget_egp, explicit_city_days)
        if suggested_cities and 'Hurghada' in inferred_cities:
            # The default country sampler has six destinations, while a
            # single phase supports at most five. Keep the coastal stop in a
            # short separate phase rather than dropping a requested-looking
            # city or making half of an open-ended trip a beach stay.
            coast_days = max(3, days // 5)
            updated['phases'] = [
                {'kind': 'mixed', 'days': days - coast_days,
                 'cities': [city for city in inferred_cities if city != 'Hurghada'],
                 'interests': ['culture', 'nature']},
                {'kind': 'beach', 'days': coast_days, 'cities': ['Hurghada'],
                 'interests': ['beaches', 'nature']},
            ]
        updated['budget_usd'] = _budget_usd(message)

    try:
        validated = TripState.model_validate(updated)
        if sum(p.days for p in validated.phases) != validated.days:
            raise ValueError('Phase durations do not add up')
        for phase in validated.phases:
            if phase.days < len(phase.cities):
                raise ValueError('A city needs at least one day')
            if any(city not in available for city in phase.cities):
                raise ValueError('Unsupported city')
        itinerary = _make_plan(validated.model_dump(), 'ar' if request.language == 'Arabic' else 'en')
    except (ValueError, KeyError) as exc:
        return {'answer': ('تعذّر تحديث الخطة بهذه القيود. حاول ذكر المدن والأيام بوضوح.' if request.language == 'Arabic'
                           else 'I cannot build a feasible plan from these constraints. Please specify destinations and days.'),
                'mode': mode, 'sources': [], 'trip_state': state, 'itinerary': None}

    if request.language == 'Arabic':
        kind_ar = {'history': 'آثار وتاريخ', 'mixed': 'ثقافة واستكشاف', 'beach': 'بحر واسترخاء'}
        def day_count_ar(days):
            return 'يوم واحد' if days == 1 else 'يومين' if days == 2 else f'{days} أيام'
        summaries = [f"{day_count_ar(p['days'])} — {', '.join(CITY_AR.get(c, c) for c in p['cities'])} ({kind_ar.get(p['kind'], p['kind'])})" for p in validated.model_dump()['phases']]
        intro = ('حدّثت خطة رحلتك:' if state else
                 'اقترحت لك خطة مبدئية لهذه الجلسة. لم يُحفظ في حسابك بعد؛ استخدم زر حفظ الرحلة لو حابب ترجع لها.')
        disclaimer = '\nلا توجد حجوزات أو أسعار مؤكدة.'
    elif request.language == 'French':
        kind_fr = {'history': 'histoire', 'mixed': 'culture et découverte', 'beach': 'mer et détente'}
        summaries = [f"{p['days']} jours — {', '.join(p['cities'])} ({kind_fr.get(p['kind'], p['kind'])})" for p in validated.model_dump()['phases']]
        intro = ("J’ai mis à jour votre itinéraire :" if state else
                 "Votre itinéraire provisoire est prêt. Il n'a pas été enregistré dans votre compte ; connectez-vous pour le sauvegarder.")
        disclaimer = '\nAucun tarif, horaire ou réservation en temps réel n’est confirmé.'
    else:
        summaries = [f"{p['days']} days: {', '.join(p['cities'])} ({p['kind']})" for p in validated.model_dump()['phases']]
        intro = 'I updated your itinerary:' if state else 'Here is a draft itinerary using curated catalogue stops:'
        disclaimer = '\nNo live prices or bookings are included.'
    answer = intro + '\n' + '\n'.join(summaries) + disclaimer
    if state and any(before['interests'] != after['interests']
                     for before, after in zip(state['phases'], validated.model_dump()['phases'])):
        choice = _interest_edit(state, message, available)
        focus = next(iter(choice.values()), [])
        focus_ar = {'museums': 'المتاحف', 'food': 'الأسواق والأكل المحلي', 'history': 'الآثار'}
        focus_en = {'museums': 'museums', 'food': 'markets and local food', 'history': 'historical sites'}
        focus_fr = {'museums': 'les musées', 'food': 'les marchés et la cuisine locale', 'history': 'les sites historiques'}
        label = (focus_ar if request.language == 'Arabic' else focus_fr if request.language == 'French' else focus_en).get(focus[0], focus[0]) if focus else ''
        answer += (f'\nعدّلت اقتراحات الأنشطة حسب تفضيلك: {label}.' if request.language == 'Arabic' else
                   f'\nJ’ai adapté les visites à votre préférence pour {label}.' if request.language == 'French' else
                   f'\nI updated the suggested stops around your preference for {label}.')
    if state and validated.pace != state['pace']:
        answer += ('\nخلّيت وتيرة الرحلة أهدى مع الحفاظ على المدن والأيام.' if request.language == 'Arabic' else
                   '\nJ’ai ajusté le rythme sans changer les villes ni le nombre de jours.' if request.language == 'French' else
                   '\nI changed the trip pace while keeping the same cities and days.')
    requested_lighter_city = _lighter_city_request(message, state, available) if state else None
    if requested_lighter_city:
        city_label = CITY_AR.get(requested_lighter_city, requested_lighter_city) if request.language == 'Arabic' else requested_lighter_city
        answer += (f'\nخففت أيام {city_label} إلى زيارتين على الأكثر في اليوم مع وقت راحة. '
                   f'إجمالي الرحلة {validated.days} يوم وباقي المدن كما هي.' if request.language == 'Arabic' else
                   f'\nI made {city_label} days lighter, with at most two stops per day and time to rest. '
                   f'The trip remains {validated.days} days, and the other cities are unchanged.')
    # Make the simplifying calendar assumption visible before a visitor books.
    # A month without precise travel dates is NOT a confirmed calendar duration.
    month_mentioned = bool(re.search(
        r'(?<!\w)(?:(?:one|a)\s+month|(?:un|une)\s+mois|'
        r'شهر(?:\s+واحد|\s+كامل)?|\d{1,2}\s*(?:months?|أشهر|اشهر|شهور))(?!\w)',
        _digits(message)))
    explicit_days = bool(re.search(r'\d{1,3}\s*(?:days?|jours?|يوم|أيام|ايام)', _digits(message)))
    if not state and month_mentioned and not explicit_days:
        answer += ('\nاعتبرت «شهر» 30 يومًا للتخطيط المبدئي فقط؛ عدد الأيام الفعلي يتحدد بتاريخ الوصول والمغادرة.'
                   if request.language == 'Arabic' else
                   '\nPour ce brouillon, « un mois » correspond à 30 jours ; confirmez les dates d’arrivée et de départ.'
                   if request.language == 'French' else
                   '\nFor this draft, I assumed a month means 30 days. Confirm arrival and departure dates for the exact calendar duration.')
    if validated.accessibility_needs:
        answer += ('\nتنبيه مهم: المعالم والانتقالات في الخطة ليست معتمدة كأماكن مناسبة للكراسي المتحركة. يجب تأكيد الوصول مع كل جهة قبل الحجز.' if request.language == 'Arabic' else
                   '\nImportant : accessibilité en fauteuil roulant non vérifiée pour les visites et transports ; confirmez avec chaque opérateur avant toute réservation.' if request.language == 'French' else
                   '\nImportant: wheelchair access is NOT verified for any stops or transport. Confirm with each operator before booking.')
    if 'suggested_cities' in locals() and suggested_cities:
        answer += ('\nلأنك لم تحدد مدنًا، اقترحت مسارًا متنوعًا لزيارة مصر؛ يمكنك تغيير المدن أو عدد الأيام.'
                   if request.language == 'Arabic' else
                   '\nYou did not specify destinations, so these cities are a provisional Egypt-wide suggestion that you can change.')
    if validated.day_overrides.get(1) and validated.day_overrides[1].max_stops == 0:
        answer += ('\nاليوم الأول مخصص للوصول والراحة بلا زيارات.' if request.language == 'Arabic' else
                   '\nDay 1 is reserved for arrival and rest, with no sightseeing.')
    if validated.swimming_days:
        answer += (f'\nخصصت {validated.swimming_days} أيام سباحة كاملة، بخلاف يوم الانتقال. الدخول وحالة البحر يحتاجان تأكيدًا مع المشغّل.' if request.language == 'Arabic' else
                   f'\nReserved {validated.swimming_days} full swimming days, separate from the transfer day. Confirm beach entry and sea conditions with the operator.')
    flexible_days = sum(1 for day in itinerary['days'] if not day['stops'])
    if flexible_days:
        answer += (f'\nتنبيه: {flexible_days} يوم بدون زيارات مجدولة؛ قد تكون للانتقال أو الراحة أو السباحة أو وقت حر. راجع سبب كل يوم في الجدول. '
                   'دي مسودة قابلة للتطوير وليست برنامجًا يوميًا مكتمل التحقق.' if request.language == 'Arabic' else
                   f'\nAttention : {flexible_days} jours sans visite planifiée : transport, repos, plage ou temps libre selon le détail du jour. '
                   'Ce programme reste un brouillon, sans réservation.' if request.language == 'French' else
                   f'\nNote: {flexible_days} days have no scheduled attraction stops: transfer, rest, swimming or free time, as explained in each day. '
                   'This is a draft, not a fully verified daily itinerary.')
    if validated.budget_usd:
        answer += (f'\nسجّلت الميزانية التي ذكرتها: {validated.budget_usd:,} دولار. لا يمكن تأكيد أن الخطة داخل ميزانيتك دون عروض إقامة وانتقالات وأسعار حديثة.'
                   if request.language == 'Arabic' else
                   f'\nNoted budget: USD {validated.budget_usd:,}. This is not a live cost estimate; confirm actual accommodation and transport prices before relying on it.')
    if validated.budget_egp:
        answer += (f'\nسجلت ميزانيتك: {validated.budget_egp:,} جنيه مصري، لكن لا يمكنني التأكد أن الرحلة تناسب الميزانية دون أسعار إقامة وتنقلات حقيقية وعدد المسافرين. هل الميزانية تشمل الإقامة؟' if request.language == 'Arabic'
                   else f'\nNoted EGP {validated.budget_egp:,} budget. This is NOT a cost-verified plan; does the budget include accommodation and transport?')
    if not state and 'ambiguous_budget' in locals() and ambiguous_budget:
        answer += ('\nتوضيح مهم: ذكرت مبلغًا متبوعًا بكلمة «ألف»؛ هل الرقم بالجنيه بالفعل، أم تريد ضربه في ألف؟' if request.language == 'Arabic'
                   else '\nPlease clarify whether the stated figure is in EGP or thousands of EGP.')
    references = [{**ref, 'number': i} for i, ref in enumerate(itinerary['sources'], 1)]
    return _with_verified_dialogue(request, message, {'answer': answer, 'mode': mode, 'sources': references, 'trip_state': validated.model_dump(), 'itinerary': itinerary})


def consult_travel(request):
    """Carry explicit traveler details independently of itinerary transitions."""
    from .traveler_profile import update_profile
    original = request.trip_state.model_dump() if request.trip_state else None
    if original and is_place_information_request(request.message):
        language = _reply_language(request.message, request.language)
        result = _answer_travel_question(request.model_copy(update={'language': language}), request.message)
        return {**result, 'trip_state': original, 'itinerary': None}
    profile = (original or {}).get('traveler_profile', {})
    if not original:
        for turn in request.history:
            if turn.role == 'user':
                profile = update_profile(profile, turn.content)
    profile = update_profile(profile, request.message)
    if original and profile['children_ages'] and re.search(r'how old|what (?:are (?:the|their) )?ages|كم.*عمر|أعمار.*(?:ايه|كام)|quel.*âge', request.message, re.I) and not re.search(r'\d|[٠-٩]', request.message):
        ages = ', '.join(map(str, profile['children_ages']))
        answer = (f'أعمار الأطفال المسجلة في رحلتك: {ages} سنوات.' if request.language == 'Arabic' else
                  f'Les âges des enfants enregistrés pour ce voyage : {ages} ans.' if request.language == 'French' else
                  f'The children’s ages recorded for your trip are {ages} years.')
        return {'answer': answer, 'mode': 'local-assistant', 'trip_state': original, 'itinerary': None, 'sources': []}
    try:
        result = _consult_travel_core(request)
    except ValueError:
        return {'answer': ('القيود المطلوبة لا تتسع لها الخطة الحالية. حدد أي أيام أو مدن أو معالم تريد تغييرها؛ لم أغيّر الرحلة.'
                           if _reply_language(request.message, request.language) == 'Arabic' else
                           'The requested constraints do not fit the current trip. Which days, cities or required attractions should change? Your trip is unchanged.'),
                'mode': 'needs-clarification', 'sources': [], 'trip_state': original, 'itinerary': None}
    if original and result.get('mode') in ('needs-clarification', 'unsupported-destination'):
        # A mixed, rejected itinerary edit must not partially apply new profile fields.
        return result
    state = result.get('trip_state')
    if state:
        previous_profile = state.get('traveler_profile')
        changed = previous_profile != profile
        state = {**state, 'traveler_profile': profile}
        family_changed = bool(profile['children_ages']) and not state['family']
        if family_changed:
            state['family'] = True
        state = TripState.model_validate(state).model_dump()
        result['trip_state'] = state
        if family_changed or (changed and result.get('itinerary') is not None) or (changed and original and result.get('itinerary') is None):
            result['itinerary'] = _make_plan(state, 'ar' if request.language == 'Arabic' else 'en')
            if changed and original:
                result['answer'] = ('سجّلت تفاصيل المسافرين في الرحلة الحالية، مع الحفاظ على المدن وعدد الأيام. الإرشادات الغذائية وإمكانية الوصول تحتاج تأكيدًا من مقدمي الخدمة.'
                                    if request.language == 'Arabic' else
                                    'Les détails des voyageurs sont enregistrés. Les villes et leurs jours sont conservés. Confirmez les besoins alimentaires et l’accessibilité auprès des prestataires.' if request.language == 'French' else
                                    'Traveler details are recorded in your current trip. Cities and day allocations are preserved. Confirm dietary and access requirements with operators.')
                result['mode'] = 'local-planner'
                result['sources'] = result['itinerary'].get('sources', [])
    return result
