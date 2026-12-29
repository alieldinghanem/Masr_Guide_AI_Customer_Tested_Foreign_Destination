"""Real visitor QA for Egyptian-colloquial, context-sensitive trip edits."""
from collections import Counter
import pytest
from app.main import _chat_calls

@pytest.fixture(autouse=True)
def qa_rate_limit_isolation(monkeypatch):
    monkeypatch.setenv('CHAT_RATE_LIMIT_PER_MINUTE', '999')
    _chat_calls.clear()
    yield
    _chat_calls.clear()



def ask(client, message, state=None):
    payload = {'message': message, 'language': 'Arabic'}
    if state is not None:
        payload['trip_state'] = state
    result = client.post('/api/consult', json=payload)
    assert result.status_code == 200, result.text
    return result.json()


def ask_with_history(client, message, state, history):
    result = client.post('/api/consult', json={
        'message': message, 'language': 'Arabic', 'trip_state': state,
        'history': history,
    })
    assert result.status_code == 200, result.text
    return result.json()


def allocations(response):
    plan = response['itinerary']
    assert plan is not None, response['answer']
    return dict(Counter(day['city'] for day in plan['days']))


def test_arabic_hala_responds_to_greeting_without_catalog_error(client):
    reply = ask(client, 'هلا')
    assert reply['itinerary'] is None
    assert 'أهل' in reply['answer']
    assert 'لا توجد معلومات كافية' not in reply['answer']


def test_upcoming_egypt_trip_continues_offline_onboarding_after_greeting(client):
    reply = client.post('/api/consult', json={
        'message': 'انا جاي مصر قريب', 'language': 'Arabic',
        'history': [
            {'role': 'user', 'content': 'هلا'},
            {'role': 'assistant', 'content': 'وعليكم السلام وأهلًا بيك في Masr Guide AI! تحب نبدأ بإيه؟'},
        ],
    })
    assert reply.status_code == 200, reply.text
    payload = reply.json()
    assert payload['mode'] == 'needs-clarification'
    assert payload['itinerary'] is None
    assert 'كام يوم' in payload['answer']
    assert 'مدن' in payload['answer']
    assert 'لا توجد معلومات كافية' not in payload['answer']


def test_family_7_day_split_and_currency_are_preserved(client):
    first = ask(client, 'أهلا، عايز أزور مصر أنا ومراتي وطفلين لمدة ٧ أيام، ومهتم بالآثار والبحر. اقترح رحلة مناسبة.')
    assert first['trip_state']['days'] == 7
    assert first['trip_state']['family'] is True

    second = ask(client, 'خلّي ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة. الميزانية ٣٠٠٠ دولار.', first['trip_state'])
    assert second['trip_state']['days'] == 7, second['answer']
    assert allocations(second) == {'Cairo': 3, 'Luxor': 2, 'Hurghada': 2}
    assert second['trip_state']['budget_usd'] == 3000
    assert second['trip_state']['family'] is True


def test_diacritized_swap_preserves_other_city_days_and_budget(client):
    original = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة بميزانية ٣٠٠٠ دولار')
    assert allocations(original) == {'Cairo': 3, 'Luxor': 2, 'Hurghada': 2}
    edit = ask(client, 'بدّل الغردقة بشرم الشيخ واحتفظ بنفس عدد الأيام والميزانية', original['trip_state'])
    assert edit['trip_state']['days'] == 7
    assert edit['trip_state']['budget_usd'] == 3000
    assert allocations(edit) == {'Cairo': 3, 'Luxor': 2, 'Sharm El Sheikh': 2}


def test_cairo_day_and_evening_asks_before_changing_total(client):
    original = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    edit = ask(client, 'زوّد يوم في القاهرة يكون فيه مكان أثري الصبح وبالليل خروجة لطيفة زي خان الخليلي', original['trip_state'])
    assert edit['trip_state'] == original['trip_state']
    assert edit['itinerary'] is None
    assert 'خان الخليلي' in edit['answer']
    assert edit['mode'] == 'needs-clarification'


def test_arabic_explicit_total_extension_uses_prior_city_without_reducing_others(client):
    original = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    clarified = ask_with_history(
        client,
        'زوّد إجمالي مدة الرحلة يوم واحد، من غير ما نقلل باقي المدن',
        original['trip_state'],
        [
            {'role': 'user', 'content': 'زود يوم للقاهرة'},
            {'role': 'assistant', 'content': 'هل تريد زيادة الإجمالي أم نقل يوم من مدينة أخرى؟'},
        ],
    )
    assert clarified['mode'] == 'local-planner'
    assert clarified['trip_state']['days'] == 8
    assert allocations(clarified) == {'Cairo': 4, 'Luxor': 2, 'Hurghada': 2}
    assert 'من غير ما أقلل أيام أي مدينة أخرى' in clarified['answer']


def test_english_hyphenated_14_day_family_trip_and_followup_context(client):
    first = client.post('/api/consult', json={
        'message': 'Plan a 14-day family trip to Egypt with Cairo, Luxor, and Hurghada.',
        'language': 'English',
    })
    assert first.status_code == 200, first.text
    planned = first.json()
    assert planned['trip_state']['days'] == 14
    assert planned['trip_state']['family'] is True
    assert planned['itinerary'] is not None
    assert {'Cairo', 'Luxor', 'Hurghada'} <= set(allocations(planned))

    second = client.post('/api/consult', json={
        'message': 'Replace Hurghada with Sharm El Sheikh and keep the same duration.',
        'language': 'English', 'trip_state': planned['trip_state'],
        'history': [
            {'role': 'user', 'content': 'Plan a 14-day family trip to Egypt with Cairo, Luxor, and Hurghada.'},
            {'role': 'assistant', 'content': planned['answer'][:1500]},
        ],
    })
    assert second.status_code == 200, second.text
    edited = second.json()
    assert edited['trip_state']['days'] == 14
    assert edited['trip_state']['family'] is True
    assert 'Hurghada' not in allocations(edited)
    assert 'Sharm El Sheikh' in allocations(edited)


def test_outside_egypt_does_not_silently_replace_destination(client):
    original = ask(client, 'رحلة ٧ أيام في القاهرة')
    new = ask(client, 'طب ممكن تطلعني رحلة لروما بدل مصر؟', original['trip_state'])
    assert new['mode'] == 'unsupported-destination'
    assert new['trip_state'] == original['trip_state']


def test_family_budget_and_unaffected_stays_survive_swap(client):
    prompt = ('Plan a 14-day trip in Egypt for two adults and two children aged 6 and 10, '
              'including Cairo, Luxor and Hurghada. Our total budget is $3000.')
    first = client.post('/api/consult', json={'message': prompt, 'language': 'English'})
    assert first.status_code == 200, first.text
    plan = first.json()
    stays = allocations(plan)
    assert set(stays) == {'Cairo', 'Luxor', 'Hurghada'}
    result = client.post('/api/consult', json={
        'message': 'Replace Hurghada with Sharm El Sheikh but keep the other city stays and budget unchanged.',
        'language': 'English', 'trip_state': plan['trip_state'],
        'history': [{'role': 'user', 'content': prompt},
                    {'role': 'assistant', 'content': plan['answer'][:1500]}],
    })
    assert result.status_code == 200, result.text
    edited = result.json()
    for response in (plan, edited):
        state = response['trip_state']
        assert state['days'] == sum(allocations(response).values()) == 14
        assert state['family'] is True
        assert state['budget_usd'] == 3000
    stays['Sharm El Sheikh'] = stays.pop('Hurghada')
    assert allocations(edited) == stays


def test_cairo_extension_through_real_clarification(client):
    plan = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين شرم الشيخ بميزانية ٣٠٠٠ دولار')
    prompt = 'ممكن نزود يوم للقاهرة عشان أزور قلعة صلاح الدين الصبح وأتمشى في خان الخليلي بليل؟'
    reply = ask(client, prompt, plan['trip_state'])
    assert reply['mode'] == 'needs-clarification'
    assert reply['trip_state'] == plan['trip_state']
    edited = ask_with_history(
        client, 'أنا قصدي أزوّد إجمالي مدة الرحلة يوم واحد، من غير ما نقلل باقي المدن.',
        reply['trip_state'], [{'role': 'user', 'content': prompt},
                              {'role': 'assistant', 'content': reply['answer'][:1500]}])
    assert allocations(edited) == {'Cairo': 4, 'Luxor': 2, 'Sharm El Sheikh': 2}
    assert edited['trip_state']['days'] == 8
    assert edited['trip_state']['budget_usd'] == plan['trip_state']['budget_usd'] == 3000


@pytest.mark.parametrize('prompt', [
    'زود إجمالي مدة الرحلة يوم واحد في أسوان',
    'زود إجمالي مدة الرحلة يوم واحد من غير ما تقلل أيام القاهرة',
    'زود إجمالي مدة الرحلة ٢٤ يوم في القاهرة',
    'يوم كمان في القاهرة',
    'Another day in Cairo please',
])
def test_unclear_or_invalid_extension_never_moves_stays(client, prompt):
    original = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    response = ask_with_history(client, prompt, original['trip_state'], [
        {'role': 'user', 'content': 'زود يوم للقاهرة'},
        {'role': 'assistant', 'content': 'هل تريد زيادة المدة؟'}])
    assert response['trip_state'] == original['trip_state']
    assert response['mode'] == 'needs-clarification'


def test_old_city_must_not_leak_into_unrelated_extension(client):
    plan = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    response = ask_with_history(client, 'زود إجمالي مدة الرحلة يوم واحد', plan['trip_state'], [
        {'role': 'user', 'content': 'زود يوم للقاهرة'},
        {'role': 'assistant', 'content': 'هل تريد زيادة المدة؟'},
        {'role': 'user', 'content': 'فين أشتري تذاكر معبد الكرنك؟'},
        {'role': 'assistant', 'content': 'راجع موقع التذاكر الرسمي.'}])
    assert response['mode'] == 'needs-clarification'
    assert response['trip_state'] == plan['trip_state']


@pytest.mark.parametrize('days', range(1, 31))
@pytest.mark.parametrize('template', [
    'Extend my trip by {} days', 'Increase the total duration by {} days',
    'Extend the whole trip by {} days', 'زود إجمالي مدة الرحلة {} يوم',
    'مدد الرحلة كلها {} أيام', 'زود مدة الرحلة {} يوم',
])
def test_bilingual_relative_duration_matrix(days, template):
    from app.travel_agent import _relative_trip_extension
    for alphabet in ('0123456789', '٠١٢٣٤٥٦٧٨٩', '۰۱۲۳۴۵۶۷۸۹'):
        number = str(days).translate(str.maketrans('0123456789', alphabet))
        assert _relative_trip_extension(template.format(number)) == days


@pytest.mark.parametrize('message', [
    'Extend the whole trip to 8 days', 'زود مدة الرحلة إلى ٨ أيام',
    'زود إجمالي مدة الرحلة لـ ٨ أيام', 'Extend the whole trip by 101 days',
])
def test_no_accidental_increment(message):
    from app.travel_agent import _relative_trip_extension
    assert _relative_trip_extension(message) is None


@pytest.mark.parametrize('message,slug', [
    ('What are the exact opening hours and ticket prices for Karnak tomorrow for two foreign adults and a child aged 6?', 'KarnakTemple'),
    ('سعر تذاكر معبد الأقصر بكرة كام؟', 'LuxorTemple'),
    ('What is the entry fee for the Valley of the Kings?', 'ValleyOfKings'),
    ('What are the opening hours at Abu Simbel?', 'AbuSimbel'),
    ('تذاكر أهرامات الجيزة بكام؟', 'Pyramids'),
])
def test_tourist_ticket_question_links_to_right_site_without_edit(client, message, slug):
    plan = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    response = ask(client, message, plan['trip_state'])
    assert response['trip_state'] == plan['trip_state']
    assert response['itinerary'] is None
    assert '[1]' in response['answer']
    assert response['sources'][0]['url'].endswith('egymonuments.com/details/' + slug)


def test_provider_failure_keeps_current_trip_available(client, monkeypatch):
    from fastapi import HTTPException
    from app import travel_agent
    plan = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')

    def unavailable(*args, **kwargs):
        raise HTTPException(status_code=502, detail='simulated provider outage')

    monkeypatch.setattr(travel_agent, 'answer_chat', unavailable)
    response = ask(client, 'احكي لي عن معبد الكرنك', plan['trip_state'])
    assert response['mode'] == 'offline-fallback'
    assert response['trip_state'] == plan['trip_state']
    assert response['itinerary'] is None
    assert 'محلية' in response['answer']


def test_admission_question_does_not_invoke_trip_extractor(client, monkeypatch):
    from app import travel_agent
    plan = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    monkeypatch.setenv('AI_PROVIDER', 'gemini')
    monkeypatch.setattr(travel_agent, 'gemini_key', lambda: 'test-only')
    monkeypatch.setattr(travel_agent, '_extract_gemini', lambda *a, **kw: pytest.fail('unnecessary trip extraction'))
    response = ask(client, 'Karnak opening hours and ticket prices for children?', plan['trip_state'])
    assert response['trip_state'] == plan['trip_state']
    assert response['sources'][0]['url'].endswith('/KarnakTemple')


@pytest.mark.parametrize('path,payload', [
    ('/api/consult', {'message': 'Hello', 'language': 'English'}),
    ('/api/chat', {'message': 'Hello', 'language': 'English'}),
    ('/api/plan', {}),
])
def test_private_api_responses_not_cached(client, path, payload):
    result = client.post(path, json=payload)
    assert result.status_code in (200, 422)
    assert result.headers['cache-control'] == 'no-store'
    assert result.headers['x-content-type-options'] == 'nosniff'
    assert result.headers['x-frame-options'] == 'DENY'


def test_short_extra_day_then_extend_preserves_other_cities(client):
    first = ask(client, 'رحلة ٧ أيام: ٣ أيام في القاهرة، ويومين الأقصر، ويومين الغردقة')
    prompt = 'Another day in Cairo please'
    question = ask(client, prompt, first['trip_state'])
    assert question['mode'] == 'needs-clarification'
    reply = ask_with_history(client, 'Extend the whole trip', first['trip_state'], [
        {'role': 'user', 'content': prompt}, {'role': 'assistant', 'content': question['answer']}])
    assert allocations(reply) == {'Cairo': 4, 'Luxor': 2, 'Hurghada': 2}


@pytest.mark.parametrize('cited', [True, False])
def test_search_request_alone_does_not_prove_live_citations(monkeypatch, cited):
    import io
    import json
    from app import gemini_client as gemini
    monkeypatch.setattr(gemini, 'gemini_key', lambda: 'test-only')
    monkeypatch.setenv('GEMINI_MODEL', 'test-grounding')
    monkeypatch.setenv('GEMINI_SEARCH_GROUNDING', 'true')
    assert gemini.search_grounding_enabled()

    def fake_provider(request, **kwargs):
        assert {'google_search': {}} in json.loads(request.data)['tools']
        page = {'web': {'uri': 'https://egymonuments.com/details/KarnakTemple', 'title': 'Karnak'}}
        metadata = {'webSearchQueries': ['Karnak'], 'groundingChunks': [page, page] if cited else []}
        return io.BytesIO(json.dumps({'candidates': [{
            'content': {'parts': [{'text': 'Check the site.'}]},
            'finishReason': 'STOP', 'groundingMetadata': metadata,
        }]}).encode())

    monkeypatch.setattr(gemini, 'urlopen', fake_provider)
    response = gemini.generate_grounded('Karnak', 'Provide sources')
    assert response['grounding']['grounded'] is cited
    assert len(response['sources']) == int(cited)
