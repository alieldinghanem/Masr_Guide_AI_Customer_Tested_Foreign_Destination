from app import community
from app.main import app
import pytest


@pytest.mark.parametrize('visibility', ['private', 'public', 'invite'])
def test_groups(client, monkeypatch, visibility):
    from app import security
    from collections import defaultdict, deque
    monkeypatch.setattr(security, '_guard_hits', defaultdict(deque))
    monkeypatch.setattr(community, 'posting_enabled', lambda: True)
    base = '/api/community/groups'
    user = {'id': 'owner'}
    app.dependency_overrides[community.current_user] = lambda: user
    try:
        result = client.post(base, json=dict(name='Dahab divers', about='Welcome divers', visibility=visibility))
        assert result.status_code == 200, result.text
        path = base + '/' + result.json()['id']
        assert client.post(path+'/messages', json={'body':'Meet at the beach'}).status_code == 200
        details = client.get(path).json()
        user['id'] = 'guest'
        assert client.post(path+'/messages', json={'body':'Not a member'}).status_code == (404 if visibility == 'invite' else 403)
        if visibility == 'invite':
            assert client.get(base).json() == []
            assert client.get(path).status_code == 404
            invite = dict(code=details['code'])
            assert client.post(base+'/redeem', json=invite).status_code == 200
            assert client.post(base+'/redeem', json=invite).status_code == 404
        else:
            assert client.post(path+'/join').status_code == 200
            if visibility == 'private':
                assert client.get(path).status_code == 403
                user['id'] = 'owner'
                badge = client.get(path).json()['members'][0]['badge']
                user['id'] = 'guest'
                assert client.post(path+'/approve/'+badge).status_code == 403
                user['id'] = 'owner'
                assert client.post(path+'/approve/'+badge).status_code == 200
                user['id'] = 'guest'
        data = client.get(path).json()
        assert 'members' not in data and 'code' not in data
        assert data['messages'][0]['body'] == 'Meet at the beach'
        assert client.post(path+'/messages', json={'body':'Thanks for sharing'}).status_code == 200
        assert 'Thanks for sharing' not in client.get('/api/community/posts').text
        user['id'] = 'owner'
        badge = client.get(path).json()['members'][0]['badge']
        assert client.post(path+'/block/'+badge).status_code == 200
        user['id'] = 'guest'
        assert client.get(path).status_code == 403
        assert client.post(path+'/join').status_code == 403
        assert len(community.export_account_content('guest')['group_posts']) == 1
        community.delete_account_content('guest')
        assert not community.export_account_content('guest')['groups']
        user['id'] = 'owner'
        assert len(client.get(path).json()['messages']) == 1
        community.delete_account_content('owner')
        assert client.get(path).status_code == 404
    finally:
        app.dependency_overrides.pop(community.current_user, None)
