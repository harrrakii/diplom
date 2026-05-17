import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from rest_framework.test import APIClient

from messenger.models import Subject


User = get_user_model()


@pytest.fixture
def regular_user(db):
    return User.objects.create_user(username='regular_user', password='secret123')


@pytest.fixture
def admin_user(db):
    return User.objects.create_user(username='admin_user', password='secret123', is_staff=True)


@pytest.fixture
def auth_client(regular_user):
    client = APIClient()
    client.force_authenticate(user=regular_user)
    return client


@pytest.fixture
def admin_client(admin_user):
    client = APIClient()
    client.force_authenticate(user=admin_user)
    return client


@pytest.mark.django_db
def test_method_package_number_out_of_range_returns_400(admin_client):
    subject = Subject.objects.create(name='Математика')

    resp = admin_client.post(
        '/api/method-packages/',
        {
            'subject': subject.id,
            'method_number': 13,
            'title': 'Недопустимый методпакет',
        },
        format='json',
    )

    assert resp.status_code == 400
    assert 'method_number' in resp.data


@pytest.mark.django_db
def test_subject_create_forbidden_for_regular_user(auth_client):
    resp = auth_client.post('/api/subjects/', {'name': 'ForbiddenSubject'}, format='json')

    assert resp.status_code == 403


@pytest.mark.django_db
def test_sql_injection_in_search_does_not_break_api(auth_client):
    payload = {'search': "' OR 1=1--"}
    resp = auth_client.get('/api/method-packages/', payload)

    assert resp.status_code == 200
    assert isinstance(resp.data, (list, dict))
    if isinstance(resp.data, dict):
        assert 'results' in resp.data or 'count' in resp.data


@pytest.mark.django_db
def test_unauthenticated_user_cannot_create_method_package():
    subject = Subject.objects.create(name='Физика')

    client = APIClient()
    resp = client.post(
        '/api/method-packages/',
        {
            'subject': subject.id,
            'method_number': 1,
            'title': 'Методпакет 1',
        },
        format='json',
    )

    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_migrations_applied():
    tables = set(connection.introspection.table_names())

    assert 'messenger_subject' in tables
    assert 'messenger_methodpackage' in tables
    assert 'messenger_group' in tables
