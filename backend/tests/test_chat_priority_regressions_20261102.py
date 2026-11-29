"""Direct regression tests for the customer-reported chatbot failures."""
from collections import Counter

import pytest

from app import travel_agent
from app.database import initialize
from app.guide import offline_answer
from app.conversation_router import special_reply
from app.schemas import ChatTurn, ConsultRequest
from app.travel_agent import consult_travel


def test_arrival_intro_asks_for_trip_details_even_when_gemini_is_configured(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('GEMINI_API_KEY', 'test-only-key')
    initialize()
    for message, language, expected in (
        ("I'm coming to Egypt soon", 'English', 'How many days'),
        ('أنا جاي مصر قريب', 'Arabic', 'كام يوم'),
    ):
        result = consult_travel(ConsultRequest(message=message, language=language))
        assert result['mode'] == 'needs-clarification'
        assert result['itinerary'] is None and result['trip_state'] is None
        assert expected in result['answer']


def test_chat_planning_starter_asks_for_duration_without_inventing_it(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    for message, language, expected in (
        ('I want to plan a trip to Egypt. Help me choose the length, cities and interests one step at a time.', 'English', 'How many days'),
        ('عايز أخطط رحلة لمصر. ساعدني أحدد المدة والمدن والاهتمامات خطوة بخطوة.', 'Arabic', 'كم يوم'),
    ):
        reply = consult_travel(ConsultRequest(message=message, language=language))
        assert expected in reply['answer']
        assert reply['itinerary'] is None and reply['trip_state'] is None


def _allocation(reply):
    return dict(Counter(day['city'] for day in reply['itinerary']['days']))


def test_explicit_arabic_total_extension_preserves_every_other_city(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    original = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة',
        language='Arabic',
    ))
    reply = consult_travel(ConsultRequest(
        message='زوّد إجمالي مدة الرحلة يوم واحد، من غير ما نقلل باقي المدن',
        language='Arabic', trip_state=original['trip_state'],
        history=[
            ChatTurn(role='user', content='زود يوم للقاهرة'),
            ChatTurn(role='assistant', content='هل تريد زيادة الإجمالي أم نقل يوم من مدينة أخرى؟'),
        ],
    ))
    assert reply['mode'] == 'local-planner'
    assert reply['trip_state']['days'] == 8
    assert _allocation(reply) == {'Cairo': 4, 'Luxor': 2, 'Hurghada': 2}


def test_day_increase_requires_an_explicit_total_extension_or_a_named_donor(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    initialize()
    start = consult_travel(ConsultRequest(
        message='Plan 14 days in Egypt: 5 days in Cairo, 4 days in Luxor, and 5 days in Hurghada.',
        language='English',
    ))
    assert _allocation(start) == {'Cairo': 5, 'Luxor': 4, 'Hurghada': 5}
    state = start['trip_state']
    monkeypatch.setenv('AI_PROVIDER', 'gemini')
    monkeypatch.setenv('GEMINI_API_KEY', 'test-only-key')
    monkeypatch.setattr(travel_agent, '_extract_gemini',
                        lambda *args, **kwargs: {'action': 'edit', 'extra_day_city': 'Luxor'})
    for message, language, clarity in (
        ('Add one day to Luxor', 'English', 'extend the whole trip'),
        ('زود يوم للأقصر', 'Arabic', 'زيادة إجمالي'),
        ('ضيف يومين للأقصر', 'Arabic', 'زيادة إجمالي'),
    ):
        reply = consult_travel(ConsultRequest(message=message, language=language, trip_state=state))
        assert reply['mode'] == 'needs-clarification'
        assert reply['trip_state'] == state
        assert reply['itinerary'] is None
        assert clarity in reply['answer']

    monkeypatch.setenv('AI_PROVIDER', 'offline')
    for message, language, expected in (
        ('زود إجمالي الرحلة يوم للأقصر', 'Arabic', {'Cairo': 5, 'Luxor': 5, 'Hurghada': 5}),
        ('Move 1 day from Cairo to Luxor', 'English', {'Cairo': 4, 'Luxor': 5, 'Hurghada': 5}),
    ):
        reply = consult_travel(ConsultRequest(message=message, language=language, trip_state=state))
        assert _allocation(reply) == expected


@pytest.mark.parametrize(('request_text', 'language', 'choice', 'choice_language', 'expected'), [
    ('زوّد يوم للأقصر', 'Arabic', 'زود الإجمالي', 'Arabic',
     {'Cairo': 5, 'Luxor': 5, 'Hurghada': 5}),
    ('ضيف يومين للأقصر', 'Arabic', 'انقلهم من القاهرة', 'Arabic',
     {'Cairo': 3, 'Luxor': 6, 'Hurghada': 5}),
    ('Add one more day to Luxor', 'English', 'Extend the whole trip', 'English',
     {'Cairo': 5, 'Luxor': 5, 'Hurghada': 5}),
    ('Add 2 days to Luxor', 'English', 'Move them from Cairo', 'English',
     {'Cairo': 3, 'Luxor': 6, 'Hurghada': 5}),
    ('Add two days to Luxor', 'English', 'زود إجمالي الرحلة', 'Arabic',
     {'Cairo': 5, 'Luxor': 6, 'Hurghada': 5}),
])
def test_day_increase_follows_the_travelers_short_answer(
        client, monkeypatch, request_text, language, choice, choice_language, expected):
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    monkeypatch.setenv('CHAT_RATE_LIMIT_PER_MINUTE', '1000')

    def send(**payload):
        response = client.post('/api/consult', json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    start = send(
        message='Plan 14 days for my family: 5 days in Cairo, 4 days in Luxor, and 5 days in Hurghada.',
        language='English',
    )
    state = start['trip_state']
    assert _allocation(start) == {'Cairo': 5, 'Luxor': 4, 'Hurghada': 5}
    pending = send(message=request_text, language=language, trip_state=state)
    assert pending['mode'] == 'needs-clarification'
    assert pending['trip_state'] == state
    assert pending['itinerary'] is None

    result = send(message=choice, language=choice_language, trip_state=state, history=[
        {'role': 'user', 'content': request_text},
        {'role': 'assistant', 'content': pending['answer']},
    ])
    assert result['mode'] == 'local-planner'
    assert _allocation(result) == expected
    assert result['trip_state']['days'] == sum(expected.values())
    assert {phase['cities'][0]: phase['days'] for phase in result['trip_state']['phases']} == expected
    assert [phase['cities'] for phase in result['trip_state']['phases']] == [
        phase['cities'] for phase in state['phases']
    ]
    assert state['family'] is True
    assert {k: v for k, v in result['trip_state'].items() if k not in ('days', 'phases')} == {
        k: v for k, v in state.items() if k not in ('days', 'phases')
    }
    assert ('الأقصر' if choice_language == 'Arabic' else 'Luxor') in result['answer']


def test_day_increase_rejects_stale_context_and_impossible_changes(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    initialize()
    start = consult_travel(ConsultRequest(
        message='Plan 29 days: 2 days in Cairo, 15 days in Luxor, and 12 days in Hurghada.',
        language='English',
    ))
    state = start['trip_state']
    assert _allocation(start) == {'Cairo': 2, 'Luxor': 15, 'Hurghada': 12}
    command = 'Add two days to Luxor'
    pending = consult_travel(ConsultRequest(message=command, trip_state=state))
    assert pending['mode'] == 'needs-clarification'
    past = [ChatTurn(role='user', content=command), ChatTurn(role='assistant', content=pending['answer'])]
    for choice, history, reason in (
        ('Extend the whole trip', past, '30 days'),
        ('Move them from Cairo', past, 'at least one day'),
        ('Move them from Aswan', past, 'Both cities'),
        ('Extend the whole trip', [], 'Tell me how many days'),
        ('Extend the whole trip', past + [
            ChatTurn(role='user', content='Where is the Luxor Temple?'),
            ChatTurn(role='assistant', content='Luxor Temple is on the east bank of the Nile.'),
        ], 'Tell me how many days'),
        ('Extend the whole trip', [
            ChatTurn(role='user', content='Do not add one day to Luxor'),
            past[1],
        ], 'Tell me how many days'),
    ):
        result = consult_travel(ConsultRequest(message=choice, history=history, trip_state=state))
        assert result['mode'] == 'needs-clarification'
        assert reason in result['answer']
        assert result['trip_state'] == state
        assert result['itinerary'] is None


@pytest.mark.parametrize(('question', 'language', 'confirmation', 'reply_language'), [
    ('ظبّطلي الدنيا', 'Arabic', 'تمام نفّذ الاقتراح', 'Arabic'),
    ('Review my itinerary', 'English', 'اعمل كده', 'Arabic'),
    ('ظبطلي الرحلة', 'Arabic', 'Apply the suggestion', 'English'),
])
def test_review_offers_a_single_verified_change_then_applies_it(
        tmp_path, monkeypatch, question, language, confirmation, reply_language):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    initialize()
    original = consult_travel(ConsultRequest(
        message='Plan 14 days for my family: 5 days in Cairo, 4 days in Luxor, and 5 days in Hurghada.',
    ))
    state = original['trip_state']
    monkeypatch.setenv('AI_PROVIDER', 'gemini')
    monkeypatch.setenv('GEMINI_API_KEY', 'test-only-key')
    monkeypatch.setattr(travel_agent, '_extract_gemini', lambda *a, **kw: pytest.fail('Review must stay local'))
    proposal = consult_travel(ConsultRequest(message=question, language=language, trip_state=state))
    assert proposal['mode'] == 'needs-clarification'
    assert proposal['trip_state'] == state
    assert proposal['itinerary'] is None
    assert ('نفّذ الاقتراح' if language == 'Arabic' else 'Apply the suggestion') in proposal['answer']
    history = [
        ChatTurn(role='user', content=question),
        ChatTurn(role='assistant', content=proposal['answer']),
    ]
    approved = consult_travel(ConsultRequest(
        message=confirmation, language=reply_language, trip_state=state, history=history,
    ))
    assert approved['mode'] == 'local-planner'
    assert _allocation(approved) == _allocation(original)
    assert approved['trip_state']['phases'] == state['phases']
    overrides = approved['trip_state']['day_overrides']
    assert len(overrides) == 1
    day = next(iter(overrides))
    assert overrides[day] == {'max_stops': 1, 'family_friendly': True}
    assert len(original['itinerary']['days'][day - 1]['stops']) > 1
    stop = approved['itinerary']['days'][day - 1]['stops']
    assert len(stop) == 1
    assert stop[0]['place']['name_ar' if language == 'Arabic' else 'name'] in proposal['answer']
    planner_language = 'ar' if reply_language == 'Arabic' else 'en'
    previous = travel_agent._make_plan(state, planner_language)['days']
    assert all(before == after for before, after in zip(previous, approved['itinerary']['days'], strict=True)
               if before['day'] != day)

    for answer, recent in (
        ('تمام', history),
        (confirmation, [history[0], ChatTurn(role='assistant', content='An unrelated answer.')]),
        (confirmation, history + [
            ChatTurn(role='user', content='Where is Karnak?'),
            ChatTurn(role='assistant', content='It is in Luxor.'),
        ]),
    ):
        no_change = consult_travel(ConsultRequest(
            message=answer, language=reply_language, trip_state=state, history=recent,
        ))
        assert no_change['trip_state'] == state
        assert no_change['itinerary'] is None
    repeated = consult_travel(ConsultRequest(
        message=confirmation, language=reply_language, trip_state=approved['trip_state'], history=history,
    ))
    assert repeated['trip_state'] == approved['trip_state']
    assert repeated['itinerary'] is None


def test_trip_review_without_an_itinerary_asks_for_the_trip_details(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    initialize()
    result = consult_travel(ConsultRequest(message='ممكن تظبطلي الدنيا؟', language='Arabic'))
    assert result['mode'] == 'needs-clarification'
    assert result['trip_state'] is None
    assert result['itinerary'] is None
    assert 'كام يوم' in result['answer']


def test_total_extension_with_protected_cities_targets_only_named_city(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    original = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة',
        language='Arabic',
    ))
    for message, language in (
        ('ممكن تزود إجمالي الرحلة يومين في القاهرة من غير تغيير الأقصر والغردقة؟', 'Arabic'),
        ('Increase total trip duration by 2 days in Cairo without changing Luxor or Hurghada.', 'English'),
        ('Increase total trip duration by 2 days in Cairo and keep Luxor and Hurghada unchanged.', 'English'),
    ):
        reply = consult_travel(ConsultRequest(
            message=message, language=language, trip_state=original['trip_state'],
        ))
        assert reply['mode'] == 'local-planner'
        assert reply['trip_state']['days'] == 9
        assert _allocation(reply) == {'Cairo': 5, 'Luxor': 2, 'Hurghada': 2}

    protected_only = consult_travel(ConsultRequest(
        message='زود إجمالي الرحلة يومين من غير تغيير القاهرة والأقصر والغردقة',
        language='Arabic', trip_state=original['trip_state'],
    ))
    assert protected_only['mode'] == 'needs-clarification'
    assert protected_only['trip_state'] == original['trip_state']


def test_hyphenated_english_family_trip_keeps_context_on_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    first = consult_travel(ConsultRequest(
        message='Plan a 14-day family trip to Egypt with Cairo, Luxor, and Hurghada.',
        language='English',
    ))
    assert first['trip_state']['days'] == 14
    assert first['trip_state']['family'] is True
    assert {'Cairo', 'Luxor', 'Hurghada'} <= set(_allocation(first))

    second = consult_travel(ConsultRequest(
        message='Replace Hurghada with Sharm El Sheikh and keep the same duration.',
        language='English', trip_state=first['trip_state'],
        history=[
            ChatTurn(role='user', content='Plan a 14-day family trip to Egypt with Cairo, Luxor, and Hurghada.'),
            ChatTurn(role='assistant', content=first['answer'][:1500]),
        ],
    ))
    assert second['trip_state']['days'] == 14
    assert second['trip_state']['family'] is True
    assert _allocation(first)['Luxor'] >= 2
    assert _allocation(second) == {'Cairo': 5, 'Luxor': 2, 'Sharm El Sheikh': 7}


def test_lighter_cairo_family_followup_keeps_city_days_and_other_stops(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    first = consult_travel(ConsultRequest(
        message='We are a family visiting Egypt for 14 days. Please split the trip between Cairo, Luxor, and Hurghada.',
        language='English',
    ))
    second = consult_travel(ConsultRequest(
        message='Can we make the Cairo part easier for our children without changing the 14-day total?',
        language='English', trip_state=first['trip_state'],
    ))
    assert second['trip_state']['days'] == 14
    assert second['trip_state']['family'] is True
    assert second['trip_state']['lighter_cities'] == ['Cairo']
    assert _allocation(second) == _allocation(first)
    assert 'Cairo days lighter' in second['answer']
    before = {day['day']: day for day in first['itinerary']['days']}
    for day in second['itinerary']['days']:
        old = before[day['day']]
        if day['city'] == 'Cairo':
            assert len(day['stops']) <= 2
            assert day['estimated_activity_minutes'] <= 240
            assert len(day['stops']) <= len(old['stops'])
        else:
            assert day['stops'] == old['stops']
    assert second['itinerary']['total_places'] == sum(len(day['stops']) for day in second['itinerary']['days'])
    assert {source['id'] for source in second['itinerary']['sources']} == {
        stop['place']['id'] for day in second['itinerary']['days'] for stop in day['stops']
    }

    again = consult_travel(ConsultRequest(message='Make Cairo days lighter, please', language='English',
                                           trip_state=second['trip_state']))
    assert again['trip_state'] == second['trip_state'] and again['itinerary'] is None


def test_arabic_lighter_city_followup_does_not_move_days(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    first = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة', language='Arabic',
    ))
    second = consult_travel(ConsultRequest(
        message='خفف زيارات القاهرة للأطفال وخلي إجمالي الرحلة ٧ أيام', language='Arabic',
        trip_state=first['trip_state'],
    ))
    assert second['trip_state']['lighter_cities'] == ['Cairo']
    assert _allocation(second) == _allocation(first)
    assert 'خففت أيام القاهرة' in second['answer']


def test_duration_followup_waits_for_cities_then_uses_context(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    direct = consult_travel(ConsultRequest(message='With my family for 14 days.', language='English'))
    assert direct['mode'] == 'needs-clarification' and direct['trip_state'] is None
    for greeting, duration, destinations, language in (
        ("I'm coming to Egypt soon.", 'With my family for 14 days.', 'Cairo, Luxor and Hurghada.', 'English'),
        ('أنا جاي مصر قريب', 'هقعد ١٤ يوم مع عيلتي', 'القاهرة والأقصر والغردقة', 'Arabic'),
    ):
        first = consult_travel(ConsultRequest(message=greeting, language=language))
        history = [ChatTurn(role='user', content=greeting), ChatTurn(role='assistant', content=first['answer'])]
        pending = consult_travel(ConsultRequest(message=duration, language=language, history=history))
        assert pending['mode'] == 'needs-clarification'
        assert pending['trip_state'] is None
        assert pending['itinerary'] is None
        history += [ChatTurn(role='user', content=duration), ChatTurn(role='assistant', content=pending['answer'])]
        complete = consult_travel(ConsultRequest(message=destinations, language=language, history=history))
        assert complete['mode'] == 'local-planner'
        assert complete['trip_state']['days'] == 14
        assert complete['trip_state']['family'] is True
        assert {'Cairo', 'Luxor', 'Hurghada'} <= set(_allocation(complete))


def test_explicit_arabic_extension_of_shared_phase_preserves_other_cities(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    original = consult_travel(ConsultRequest(
        message='Plan a 14-day family trip: first week history in Cairo and Luxor, second week beaches in Hurghada.',
        language='English',
    ))
    assert _allocation(original) == {'Cairo': 5, 'Luxor': 2, 'Hurghada': 7}
    reply = consult_travel(ConsultRequest(
        message='زود إجمالي الرحلة يومين في القاهرة', language='Arabic',
        trip_state=original['trip_state'],
    ))
    assert reply['mode'] == 'local-planner'
    assert reply['trip_state']['days'] == 16
    assert _allocation(reply) == {'Cairo': 7, 'Luxor': 2, 'Hurghada': 7}


def test_total_extension_without_a_city_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    original = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة',
        language='Arabic',
    ))
    reply = consult_travel(ConsultRequest(
        message='زوّد إجمالي مدة الرحلة يوم واحد، من غير ما نقلل باقي المدن',
        language='Arabic', trip_state=original['trip_state'],
    ))
    assert reply['mode'] == 'needs-clarification'
    assert reply['trip_state'] == original['trip_state']
    assert reply['itinerary'] is None


def test_ambiguous_city_increase_never_steals_a_day(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    original = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة',
        language='Arabic',
    ))
    reply = consult_travel(ConsultRequest(
        message='زود يوم للقاهرة', language='Arabic',
        trip_state=original['trip_state'],
    ))
    assert reply['mode'] == 'needs-clarification'
    assert reply['trip_state'] == original['trip_state']
    assert reply['itinerary'] is None


def test_edit_command_without_a_trip_does_not_invent_one(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    for message in ('زود يوم للقاهرة', 'زود إجمالي الرحلة يوم واحد في القاهرة',
                    'بدل الغردقة بشرم الشيخ'):
        reply = consult_travel(ConsultRequest(message=message, language='Arabic'))
        assert reply['mode'] == 'needs-clarification'
        assert reply['trip_state'] is None
        assert reply['itinerary'] is None
        assert 'لسه ما عنديش رحلة' in reply['answer']

    for message in ('Add one day to Cairo', 'Add one more day to Cairo'):
        english = consult_travel(ConsultRequest(message=message, language='English'))
        assert english['mode'] == 'needs-clarification'
        assert english['trip_state'] is None
    replacement = consult_travel(ConsultRequest(
        message='Replace Hurghada with Sharm El Sheikh', language='English'))
    assert replacement['mode'] == 'needs-clarification'
    assert replacement['trip_state'] is None


def test_new_arabic_trip_uses_correct_day_units(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    reply = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة',
        language='Arabic',
    ))
    assert '3 أيام — القاهرة' in reply['answer']
    assert 'يومين — الأقصر' in reply['answer']
    assert 'يومين — الغردقة' in reply['answer']


def test_empty_catalog_fallback_never_shows_the_dead_end_message():
    answer = offline_answer([], 'Arabic')
    assert 'مدة الرحلة' in answer
    assert 'الآثار' in answer
    assert 'لا توجد معلومات كافية' not in answer
    assert 'مزود الذكاء الاصطناعي' not in answer


def test_colloquial_single_city_two_day_stay_creates_a_plan(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    reply = consult_travel(ConsultRequest(message='عايز أزور اسكندريه يومين', language='Arabic'))
    assert reply['trip_state']['days'] == 2
    assert [day['city'] for day in reply['itinerary']['days']] == ['Alexandria', 'Alexandria']


def test_current_admission_price_variants_do_not_return_catalogue_description():
    for message in ('سعر تذكرة قلعة صلاح الدين النهارده كام؟',
                    'بكام دخول قلعة صلاح الدين؟',
                    'What is the entry fee for the Citadel today?'):
        language = 'Arabic' if 'قلعة' in message else 'English'
        reply = special_reply(message, language)
        assert reply['mode'] == 'local-assistant'
        assert 'سعر' in reply['answer'] or 'price' in reply['answer']


@pytest.mark.parametrize(('message', 'language', 'name'), [
    ('Recommend a beach for swimming in Dahab, not diving. I am with children.', 'English', 'Dahab public beaches'),
    ('رشحلي شاطئ للسباحة في دهب، مش مكان غطس. الأطفال أعمارهم ٤ و٧ سنين.', 'Arabic', 'شواطئ دهب العامة'),
])
def test_place_recommendation_with_children_does_not_edit_the_trip(tmp_path, monkeypatch, message, language, name):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    initialize()
    start = consult_travel(ConsultRequest(
        message='Plan 14 days: 5 days in Cairo, 4 days in Luxor, and 5 days in Hurghada.',
    ))
    state = start['trip_state']
    assert state['family'] is False
    for trip in (None, state):
        reply = consult_travel(ConsultRequest(message=message, language=language, trip_state=trip))
        assert reply['mode'] == 'local-assistant'
        assert name in reply['answer']
        assert reply['sources'][0]['id'] == 'coast:dahab'
        assert reply['trip_state'] == trip
        assert reply['itinerary'] is None


@pytest.mark.parametrize(('message', 'language', 'instruction'), [
    ('How much is a Grand Egyptian Museum ticket for a non-Egyptian adult?', 'English', 'Non-Egyptian Adult'),
    ('بكام دخول المتحف المصري الكبير لشخص بالغ أجنبي؟', 'Arabic', 'بالغ غير مصري'),
    ('Combien coûte un billet pour le Grand Musée égyptien ?', 'French', 'catégorie de visiteur'),
])
def test_gem_ticket_question_links_to_official_ticketing_without_a_live_quote(
        tmp_path, monkeypatch, message, language, instruction):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.setenv('AI_PROVIDER', 'offline')
    initialize()
    start = consult_travel(ConsultRequest(message='Plan 5 days in Cairo.'))
    for trip in (None, start['trip_state']):
        result = consult_travel(ConsultRequest(message=message, language=language, trip_state=trip))
        assert result['mode'] == 'local-assistant'
        assert instruction in result['answer']
        assert result['sources'][0]['url'] == 'https://tickets.gem.eg/'
        assert result['itinerary'] is None
        assert result['trip_state'] == trip


def test_compound_citadel_history_and_evening_outing_answers_both_parts(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    reply = consult_travel(ConsultRequest(
        message='ممكن تحكيلي عن قلعة صلاح الدين وتساعدني أختار مكان للفسحة بالليل؟',
        language='Arabic',
    ))
    assert 'قلعة صلاح الدين' in reply['answer']
    assert 'خان الخليلي' in reply['answer']
    assert 'مفتوح مساءً' in reply['answer']
    assert [source['id'] for source in reply['sources']] == ['citadel', 'khan-el-khalili']

    another = consult_travel(ConsultRequest(
        message='احكيلي عن متحف الفن الإسلامي ورشحلي خروجة بالليل', language='Arabic',
    ))
    assert 'متحف الفن الإسلامي' in another['answer']
    assert 'خان الخليلي' in another['answer']
    assert [source['id'] for source in another['sources']] == ['museum-of-islamic-art', 'khan-el-khalili']

    hours = consult_travel(ConsultRequest(
        message='هل متحف الفن الإسلامي مفتوح بالليل؟', language='Arabic',
    ))
    assert hours['mode'] == 'local-assistant'
    assert 'ماقدرش أؤكد' in hours['answer']


def test_vague_followup_uses_existing_trip_duration(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'travel.sqlite3'))
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    initialize()
    original = consult_travel(ConsultRequest(
        message='رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة',
        language='Arabic',
    ))
    reply = consult_travel(ConsultRequest(
        message='طيب إيه أحسن حاجة أعملها؟', language='Arabic',
        trip_state=original['trip_state'],
    ))
    assert reply['trip_state'] == original['trip_state']
    assert reply['itinerary'] is None
    assert '7 أيام' in reply['answer']
    assert 'كام يوم' not in reply['answer']
