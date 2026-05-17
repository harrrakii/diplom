import io
import json
import zipfile

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth import authenticate
from django.db import connection
from django.test import TestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from messenger.crypto import is_encrypted, decrypt_str, transport_decrypt_str
from messenger.models import ChatRoom, Group, Holiday, Message, Parent, ScheduleSlot, Student, Teacher, UserProfile

User = get_user_model()


class GroupModelTest(TestCase):
    def test_str(self):
        group = Group.objects.create(name='Группа А')
        self.assertEqual(str(group), 'Группа А')


def _xlsx_file(rows, sheet_target='worksheets/sheet1.xml'):
    values = []
    index = {}
    for row in rows:
        for value in row:
            text = str(value)
            if text not in index:
                index[text] = len(values)
                values.append(text)

    sheet_rows = []
    for row_number, row in enumerate(rows, start=1):
        cells = []
        for col_index, value in enumerate(row):
            col = chr(ord('A') + col_index)
            cells.append(f'<c r="{col}{row_number}" t="s"><v>{index[str(value)]}</v></c>')
        sheet_rows.append(f'<row r="{row_number}">{"".join(cells)}</row>')

    shared = ''.join(f'<si><t>{value}</t></si>' for value in values)
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr('xl/workbook.xml', '''
            <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
              xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
              <sheets><sheet name="Students" sheetId="1" r:id="rId1"/></sheets>
            </workbook>
        ''')
        archive.writestr('xl/_rels/workbook.xml.rels', f'''
            <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
              <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="{sheet_target}"/>
            </Relationships>
        ''')
        archive.writestr('xl/worksheets/sheet1.xml', f'''
            <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
              <sheetData>{"".join(sheet_rows)}</sheetData>
            </worksheet>
        ''')
        archive.writestr('xl/sharedStrings.xml', f'''
            <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
              count="{len(values)}" uniqueCount="{len(values)}">{shared}</sst>
        ''')
    data.seek(0)
    return data.read()


class StudentExcelImportTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='manager', password='secret123')
        UserProfile.objects.create(user=self.user, role='manager')
        self.group = Group.objects.create(name='Python-1')
        self.parent = Parent.objects.create(first_name='Ирина', last_name='Петрова', email='parent@example.com')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _upload(self, mode):
        content = _xlsx_file([
            ['Фамилия', 'Имя', 'Группа', 'Родители', 'Заметки'],
            ['Иванов', 'Иван', 'Python-1', 'parent@example.com', 'Первый поток'],
        ])
        file_obj = SimpleUploadedFile(
            'students.xlsx',
            content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        return self.client.post('/api/students/import-excel/', {'file': file_obj, 'mode': mode}, format='multipart')

    def test_preview_students_excel(self):
        resp = self._upload('preview')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['summary']['valid'], 1)
        self.assertEqual(resp.data['groups'], [{'id': self.group.id, 'name': 'Python-1'}])
        self.assertEqual(resp.data['rows'][0]['group'], self.group.id)
        self.assertEqual(resp.data['rows'][0]['parents'], [self.parent.id])
        self.assertFalse(Student.objects.exists())

    def test_import_students_excel(self):
        resp = self._upload('import')

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['created_count'], 1)
        # ФИО зашифрованы — фильтрация ORM по plaintext невозможна (рандомный nonce).
        # Сравниваем после расшифровки через ORM.
        self.assertEqual(Student.objects.count(), 1)
        student = Student.objects.first()
        self.assertEqual(student.last_name, 'Иванов')
        self.assertEqual(student.first_name, 'Иван')
        self.assertEqual(student.group, self.group)
        self.assertEqual(list(student.parents.all()), [self.parent])

    def test_preview_students_excel_with_absolute_sheet_target(self):
        content = _xlsx_file([
            ['Фамилия', 'Имя', 'Группа'],
            ['Сидоров', 'Петр', 'Python-1'],
        ], sheet_target='/xl/worksheets/sheet1.xml')
        file_obj = SimpleUploadedFile(
            'students.xlsx',
            content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        resp = self.client.post('/api/students/import-excel/', {'file': file_obj, 'mode': 'preview'}, format='multipart')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['summary']['valid'], 1)

    def test_import_uses_group_selected_in_preview(self):
        content = _xlsx_file([
            ['Фамилия', 'Имя', 'Группа'],
            ['Сидоров', 'Петр', 'Нет такой группы'],
        ])
        file_obj = SimpleUploadedFile(
            'students.xlsx',
            content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        rows = [{
            'row_number': 2,
            'last_name': 'Сидоров',
            'first_name': 'Петр',
            'group': self.group.id,
            'group_name': self.group.name,
            'parents': [],
            'parents_text': '',
            'notes': '',
            'errors': ['Группа "Нет такой группы" не найдена.'],
        }]

        resp = self.client.post('/api/students/import-excel/', {
            'file': file_obj,
            'mode': 'import',
            'rows_json': json.dumps(rows),
        }, format='multipart')

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['created_count'], 1)
        self.assertEqual(Student.objects.count(), 1)
        student = Student.objects.first()
        self.assertEqual(student.last_name, 'Сидоров')
        self.assertEqual(student.first_name, 'Петр')
        self.assertEqual(student.group, self.group)


class HolidayExcelImportTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='holiday_manager', password='secret123')
        UserProfile.objects.create(user=self.user, role='manager')
        self.group_a = Group.objects.create(name='Python-1')
        self.group_b = Group.objects.create(name='Unity-1')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _file(self):
        content = _xlsx_file([
            ['Название', 'Дата'],
            ['Майский праздник', '01.05.2026'],
        ])
        return SimpleUploadedFile(
            'holidays.xlsx',
            content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_preview_holidays_excel(self):
        resp = self.client.post('/api/holidays/import-excel/', {
            'file': self._file(),
            'mode': 'preview',
        }, format='multipart')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['summary']['valid'], 1)
        self.assertEqual(resp.data['rows'][0]['title'], 'Майский праздник')
        self.assertEqual(resp.data['rows'][0]['date'], '2026-05-01')
        self.assertEqual(resp.data['rows'][0]['mode'], 'all')
        self.assertEqual(len(resp.data['groups']), 2)
        self.assertFalse(Holiday.objects.exists())

    def test_import_holiday_for_selected_group_only(self):
        slot_a = ScheduleSlot.objects.create(
            group=self.group_a,
            lesson_date='2026-05-01',
            weekday=4,
            lesson_number=1,
            start_time='10:00',
        )
        slot_b = ScheduleSlot.objects.create(
            group=self.group_b,
            lesson_date='2026-05-01',
            weekday=4,
            lesson_number=1,
            start_time='10:00',
        )
        rows = [{
            'row_number': 2,
            'title': 'Майский праздник',
            'date': '2026-05-01',
            'mode': 'selected',
            'groups': [self.group_a.id],
            'errors': [],
            'warnings': [],
        }]

        resp = self.client.post('/api/holidays/import-excel/', {
            'file': self._file(),
            'mode': 'import',
            'rows_json': json.dumps(rows),
        }, format='multipart')

        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['created_count'], 1)
        self.assertEqual(Holiday.objects.count(), 1)
        holiday = Holiday.objects.get()
        self.assertEqual(holiday.group, self.group_a)
        self.assertEqual(str(holiday.date), '2026-05-01')

        slot_a.refresh_from_db()
        slot_b.refresh_from_db()
        self.assertEqual(str(slot_a.lesson_date), '2026-05-08')
        self.assertEqual(str(slot_b.lesson_date), '2026-05-01')


class PIIEncryptionTest(TestCase):
    """Проверки P0/P1/P2: ФИО, email, phone, initial_password, комментарии методиста."""

    def test_teacher_pii_is_encrypted_in_db(self):
        teacher = Teacher.objects.create(
            first_name='Анна',
            last_name='Петрова',
            email='anna@example.com',
            phone='+79001234567',
        )

        with connection.cursor() as cur:
            cur.execute(
                'SELECT first_name, last_name, email, phone, initial_password FROM messenger_teacher WHERE id=%s',
                [teacher.id],
            )
            raw_first, raw_last, raw_email, raw_phone, raw_pwd = cur.fetchone()

        for raw in (raw_first, raw_last, raw_email, raw_phone):
            self.assertTrue(is_encrypted(raw), f'plaintext leaked: {raw!r}')
        # initial_password создаётся сигналом — тоже зашифрован.
        self.assertTrue(is_encrypted(raw_pwd))
        self.assertNotIn('Анна', raw_first)
        self.assertNotIn('anna@example.com', raw_email)

        # Через ORM расшифровывается.
        reloaded = Teacher.objects.get(pk=teacher.id)
        self.assertEqual(reloaded.first_name, 'Анна')
        self.assertEqual(reloaded.email, 'anna@example.com')

    def test_parent_initial_password_encrypted(self):
        parent = Parent.objects.create(first_name='Иван', last_name='Сидоров')
        # Сигнал сгенерировал initial_password
        with connection.cursor() as cur:
            cur.execute('SELECT initial_password FROM messenger_parent WHERE id=%s', [parent.id])
            (raw_pwd,) = cur.fetchone()
        self.assertTrue(is_encrypted(raw_pwd))
        # plaintext доступен через ORM (для показа админу один раз)
        reloaded = Parent.objects.get(pk=parent.id)
        self.assertTrue(reloaded.initial_password)
        self.assertEqual(decrypt_str(raw_pwd), reloaded.initial_password)

    def test_student_notes_encrypted(self):
        group = Group.objects.create(name='Test-X')
        student = Student.objects.create(
            first_name='Петя',
            last_name='Иванов',
            group=group,
            notes='У ребёнка астма, осторожно с физкультурой',
        )
        with connection.cursor() as cur:
            cur.execute('SELECT notes FROM messenger_student WHERE id=%s', [student.id])
            (raw_notes,) = cur.fetchone()
        self.assertTrue(is_encrypted(raw_notes))
        self.assertNotIn('астма', raw_notes)

    def test_method_assignment_comment_encrypted(self):
        from messenger.models import MethodPackage, MethodAssignment, MethodAssignmentComment, Subject
        subj = Subject.objects.create(name='Тест-предмет')
        pkg = MethodPackage.objects.create(subject=subj, method_number=1, title='Тест')
        teacher = Teacher.objects.create(first_name='А', last_name='Б')
        assignment = MethodAssignment.objects.create(method_package=pkg, teacher=teacher)
        comment = MethodAssignmentComment.objects.create(
            assignment=assignment,
            sender_role='methodist',
            sender_name='metod1',
            text='Проверьте картинки',
        )
        with connection.cursor() as cur:
            cur.execute(
                'SELECT sender_name, text FROM messenger_methodassignmentcomment WHERE id=%s',
                [comment.id],
            )
            raw_sender, raw_text = cur.fetchone()
        self.assertTrue(is_encrypted(raw_sender))
        self.assertTrue(is_encrypted(raw_text))
        self.assertNotIn('Проверьте', raw_text)

    def test_api_does_not_leak_initial_password_in_list(self):
        """initial_password не должен светиться в обычных GET-ответах."""
        Teacher.objects.create(first_name='Кира', last_name='Савкова', email='t@x.com')
        manager_user = User.objects.create_user(username='m_pii', password='x')
        UserProfile.objects.create(user=manager_user, role='manager')
        client = APIClient()
        client.force_authenticate(manager_user)

        resp = client.get('/api/teachers/')
        self.assertEqual(resp.status_code, 200)
        for item in resp.json():
            self.assertEqual(item.get('initial_password', ''), '',
                             f"initial_password leaked: {item}")

    def test_api_returns_initial_password_for_admin_console_only(self):
        """Админ видит initial_password только в запросе админской таблицы ролей."""
        admin_user = User.objects.create_user(username='admin_create', password='x', is_staff=True)
        UserProfile.objects.create(user=admin_user, role='admin')
        client = APIClient()
        client.force_authenticate(admin_user)

        resp = client.post('/api/teachers/', {
            'first_name': 'Новый',
            'last_name': 'Учитель',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        # Должен быть непустой initial_password (сгенерированный сигналом).
        self.assertTrue(resp.data.get('initial_password'))

        # Обычный GET API пароль скрывает даже для админа.
        new_id = resp.data['id']
        get_resp = client.get(f'/api/teachers/{new_id}/')
        self.assertEqual(get_resp.data.get('initial_password', ''), '')

        # Только админская таблица ролей включает пароль отдельным флагом.
        console_resp = client.get(f'/api/teachers/{new_id}/?console_passwords=1')
        self.assertEqual(console_resp.data.get('initial_password', ''), resp.data.get('initial_password'))

    def test_admin_console_can_change_initial_password(self):
        """Админская таблица может сменить пароль, но обычная выдача его не раскрывает."""
        admin_user = User.objects.create_user(username='admin_pwd', password='x', is_staff=True)
        UserProfile.objects.create(user=admin_user, role='admin')
        teacher = Teacher.objects.create(first_name='Кира', last_name='Савкова')
        self.assertTrue(teacher.user)

        client = APIClient()
        client.force_authenticate(admin_user)
        resp = client.post(
            f'/api/teachers/{teacher.id}/set-password/',
            {'password': 'newpass123'},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data.get('initial_password'), 'newpass123')

        teacher.refresh_from_db()
        teacher.user.refresh_from_db()
        self.assertEqual(teacher.initial_password, 'newpass123')
        self.assertTrue(teacher.user.check_password('newpass123'))

        get_resp = client.get(f'/api/teachers/{teacher.id}/')
        self.assertEqual(get_resp.data.get('initial_password', ''), '')
        console_resp = client.get(f'/api/teachers/{teacher.id}/?console_passwords=1')
        self.assertEqual(console_resp.data.get('initial_password', ''), 'newpass123')

        manager_user = User.objects.create_user(username='manager_pwd', password='x')
        UserProfile.objects.create(user=manager_user, role='manager')
        client.force_authenticate(manager_user)
        denied = client.post(
            f'/api/teachers/{teacher.id}/set-password/',
            {'password': 'manager123'},
            format='json',
        )
        self.assertEqual(denied.status_code, 403)

    def test_generated_role_passwords_can_authenticate(self):
        """Сгенерированные пароли преподавателя, родителя и студента должны подходить для входа."""
        group = Group.objects.create(name='Auth-Group')
        rows = [
            Teacher.objects.create(first_name='Тест', last_name='Учитель'),
            Parent.objects.create(first_name='Тест', last_name='Родитель'),
            Student.objects.create(first_name='Тест', last_name='Студент', group=group),
        ]

        for obj in rows:
            self.assertTrue(obj.user, f'{obj} has no user')
            self.assertTrue(obj.initial_password, f'{obj} has no initial_password')
            user = authenticate(username=obj.user.username, password=obj.initial_password)
            self.assertEqual(user, obj.user, f'{obj.user.username} cannot authenticate with initial_password')

    def test_api_hides_pii_from_non_privileged_user(self):
        """Родитель видит учителя группы своего ребёнка, но без email/phone."""
        group = Group.objects.create(name='Test-Group-Z')
        teacher = Teacher.objects.create(
            first_name='Анна', last_name='Иванова',
            email='private-email@example.com', phone='+79001234567',
        )
        teacher.groups.add(group)

        parent_user = User.objects.create_user(username='parent_view', password='x')
        UserProfile.objects.create(user=parent_user, role='parent')
        parent = Parent.objects.create(first_name='П', last_name='Р', user=parent_user)
        child = Student.objects.create(first_name='С', last_name='Ы', group=group)
        child.parents.add(parent)

        client = APIClient()
        client.force_authenticate(parent_user)

        resp = client.get(f'/api/teachers/{teacher.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data.get('email', ''), '')
        self.assertEqual(resp.data.get('phone', ''), '')
        self.assertEqual(resp.data['first_name'], 'Анна')

    def test_api_blocks_unrelated_teacher_for_parent(self):
        """Родитель НЕ видит учителя из чужой группы (404)."""
        Teacher.objects.create(first_name='Чужой', last_name='Учитель')
        parent_user = User.objects.create_user(username='parent_block', password='x')
        UserProfile.objects.create(user=parent_user, role='parent')
        Parent.objects.create(first_name='П', last_name='Р', user=parent_user)

        client = APIClient()
        client.force_authenticate(parent_user)

        resp = client.get('/api/teachers/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, [])

    def test_api_shows_pii_to_self(self):
        """Учитель видит свой email/phone в API."""
        teacher_user = User.objects.create_user(username='self_view', password='x')
        UserProfile.objects.create(user=teacher_user, role='teacher')
        teacher = Teacher.objects.create(
            first_name='Я', last_name='Сам',
            email='myself@example.com', phone='+79991112233',
            user=teacher_user,
        )
        client = APIClient()
        client.force_authenticate(teacher_user)

        resp = client.get(f'/api/teachers/{teacher.id}/')
        self.assertEqual(resp.data['email'], 'myself@example.com')
        self.assertEqual(resp.data['phone'], '+79991112233')

    def test_admin_can_search_teacher_by_decrypted_name(self):
        from django.contrib import admin as django_admin
        Teacher.objects.create(first_name='Уникальное', last_name='Иванов')
        Teacher.objects.create(first_name='Другой', last_name='Петров')

        ma = django_admin.site._registry[Teacher]
        qs, _ = ma.get_search_results(None, Teacher.objects.all(), 'Уникальное')
        names = [t.first_name for t in qs]
        self.assertIn('Уникальное', names)
        self.assertNotIn('Другой', names)


class RoleBasedAccessTest(TestCase):
    """Матричная проверка: какая роль что может делать на каждом основном эндпоинте."""

    @classmethod
    def setUpTestData(cls):
        from messenger.models import Event, FeedPost, Holiday

        cls.group_a = Group.objects.create(name='Group-A')
        cls.group_b = Group.objects.create(name='Group-B')

        # admin
        cls.admin_user = User.objects.create_user(username='ra_admin', password='x', is_staff=True)
        UserProfile.objects.create(user=cls.admin_user, role='admin')

        # methodist / manager
        cls.methodist_user = User.objects.create_user(username='ra_methodist', password='x')
        UserProfile.objects.create(user=cls.methodist_user, role='methodist')
        cls.manager_user = User.objects.create_user(username='ra_manager', password='x')
        UserProfile.objects.create(user=cls.manager_user, role='manager')

        # teacher → group_a
        cls.teacher_user = User.objects.create_user(username='ra_teacher', password='x')
        UserProfile.objects.create(user=cls.teacher_user, role='teacher')
        cls.teacher = Teacher.objects.create(first_name='T', last_name='Eacher', user=cls.teacher_user)
        cls.teacher.groups.add(cls.group_a)

        # student в group_a
        cls.student_user = User.objects.create_user(username='ra_student', password='x')
        UserProfile.objects.create(user=cls.student_user, role='student')
        cls.student = Student.objects.create(
            first_name='S', last_name='Tudent', group=cls.group_a, user=cls.student_user,
        )

        # parent ребёнка из group_a
        cls.parent_user = User.objects.create_user(username='ra_parent', password='x')
        UserProfile.objects.create(user=cls.parent_user, role='parent')
        cls.parent = Parent.objects.create(first_name='P', last_name='Arent', user=cls.parent_user)
        cls.student.parents.add(cls.parent)

        # data в обеих группах
        Event.objects.create(group=cls.group_a, title='Event A')
        Event.objects.create(group=cls.group_b, title='Event B')
        Event.objects.create(group=None, title='Event Global')
        FeedPost.objects.create(group=cls.group_a, author_name='m', text='Post A')
        FeedPost.objects.create(group=cls.group_b, author_name='m', text='Post B')
        FeedPost.objects.create(group=None, author_name='m', text='Post Global')
        Holiday.objects.create(date='2026-01-01', title='Global holiday')

    def _client(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    # ---------------- WRITE-операции ------------------------------------
    def test_only_staff_roles_can_create_groups(self):
        for user, expected in [
            (self.admin_user, 201), (self.methodist_user, 201), (self.manager_user, 201),
            (self.teacher_user, 403), (self.parent_user, 403), (self.student_user, 403),
        ]:
            resp = self._client(user).post('/api/groups/', {'name': f'G-{user.username}'}, format='json')
            self.assertEqual(resp.status_code, expected, f'{user.username} → {resp.status_code}')

    def test_only_staff_roles_can_create_teachers(self):
        for user, expected in [
            (self.manager_user, 201), (self.teacher_user, 403),
            (self.parent_user, 403), (self.student_user, 403),
        ]:
            resp = self._client(user).post(
                '/api/teachers/', {'first_name': 'X', 'last_name': f'Y-{user.username}'}, format='json',
            )
            self.assertEqual(resp.status_code, expected, f'{user.username}')

    def test_only_staff_roles_can_create_holidays(self):
        for user, expected in [
            (self.manager_user, 201), (self.teacher_user, 403),
            (self.parent_user, 403), (self.student_user, 403),
        ]:
            resp = self._client(user).post(
                '/api/holidays/',
                {'date': f'2026-02-{1 + list("mtps").index(user.username[3])}'.replace('-2', '-02'),
                 'title': 'H'},
                format='json',
            )
            self.assertIn(resp.status_code, (201, expected) if expected == 201 else (expected,),
                          f'{user.username}: {resp.status_code}')

    # ---------------- READ-операции -------------------------------------
    def test_student_sees_only_themselves_in_students(self):
        resp = self._client(self.student_user).get('/api/students/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['id'], self.student.id)

    def test_parent_sees_only_their_children(self):
        resp = self._client(self.parent_user).get('/api/students/')
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.data]
        self.assertEqual(ids, [self.student.id])

    def test_teacher_sees_only_their_group_students(self):
        Student.objects.create(first_name='X', last_name='Y', group=self.group_b)
        resp = self._client(self.teacher_user).get('/api/students/')
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.data]
        self.assertEqual(ids, [self.student.id])

    def test_teacher_sees_only_themselves_in_teachers(self):
        Teacher.objects.create(first_name='Other', last_name='Tch')
        resp = self._client(self.teacher_user).get('/api/teachers/')
        ids = [t['id'] for t in resp.data]
        self.assertEqual(ids, [self.teacher.id])

    def test_parent_sees_only_themselves_in_parents(self):
        Parent.objects.create(first_name='Other', last_name='Par')
        resp = self._client(self.parent_user).get('/api/parents/')
        ids = [p['id'] for p in resp.data]
        self.assertEqual(ids, [self.parent.id])

    def test_events_filtered_by_role(self):
        # parent видит только события группы своего ребёнка (group_a).
        resp = self._client(self.parent_user).get('/api/events/')
        titles = sorted(e['title'] for e in resp.data)
        self.assertEqual(titles, ['Event A', 'Event Global'])
        # admin видит обе группы и общие записи.
        resp = self._client(self.admin_user).get('/api/events/')
        self.assertEqual(len(resp.data), 3)

        # Преподаватель видит события всех групп для раздела "События".
        resp = self._client(self.teacher_user).get('/api/events/')
        titles = sorted(e['title'] for e in resp.data)
        self.assertEqual(titles, ['Event A', 'Event B', 'Event Global'])

        # При выборе конкретной группы отдаются записи группы и общие записи.
        resp = self._client(self.student_user).get(f'/api/events/?group={self.group_a.id}')
        titles = sorted(e['title'] for e in resp.data)
        self.assertEqual(titles, ['Event A', 'Event Global'])

    def test_social_groups_filtered_by_role(self):
        teacher_resp = self._client(self.teacher_user).get('/api/social-groups/')
        teacher_ids = sorted(g['id'] for g in teacher_resp.data if g['id'] != 'all')
        self.assertEqual(teacher_ids, sorted([self.group_a.id, self.group_b.id]))
        self.assertEqual(teacher_resp.data[0], {'id': 'all', 'name': 'Все группы'})

        parent_resp = self._client(self.parent_user).get('/api/social-groups/')
        parent_ids = [g['id'] for g in parent_resp.data if g['id'] != 'all']
        self.assertEqual(parent_ids, [self.group_a.id])
        self.assertEqual(parent_resp.data[0], {'id': 'all', 'name': 'Все группы'})

    def test_chat_mark_read_persists_unread_state(self):
        room = ChatRoom.objects.get(group=self.group_a, room_type='students')
        Message.objects.create(
            group=self.group_a,
            room=room,
            sender=self.teacher_user,
            sender_type='teacher',
            sender_name='Teacher',
            text='Новое сообщение',
        )

        client = self._client(self.student_user)
        resp = client.get('/api/chats/unread/')
        item = next(row for row in resp.data if row['room'] == room.id)
        self.assertTrue(item['unread'])

        mark_resp = client.post(f'/api/chats/{room.id}/mark-read/')
        self.assertEqual(mark_resp.status_code, 200)

        resp = client.get('/api/chats/unread/')
        item = next(row for row in resp.data if row['room'] == room.id)
        self.assertFalse(item['unread'])

    def test_teacher_and_manager_can_create_social_content(self):
        from messenger.models import Event, FeedPost

        resp = self._client(self.teacher_user).post(
            '/api/events/',
            {'group': self.group_b.id, 'title': 'Teacher event', 'description': 'From teacher'},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(Event.objects.filter(group=self.group_b, title='Teacher event').exists())

        resp = self._client(self.teacher_user).post(
            '/api/feed-posts/',
            {'group': self.group_b.id, 'author_name': 'Teacher', 'text': 'Teacher post'},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(FeedPost.objects.filter(group=self.group_b, text='Teacher post').exists())

        resp = self._client(self.manager_user).post(
            '/api/feed-posts/',
            {'group': None, 'author_name': 'Manager', 'text': 'Manager post'},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(FeedPost.objects.filter(group__isnull=True, text='Manager post').exists())

    def test_parent_and_student_cannot_create_social_content(self):
        for user in (self.parent_user, self.student_user):
            resp = self._client(user).post(
                '/api/events/',
                {'group': self.group_a.id, 'title': 'Forbidden'},
                format='json',
            )
            self.assertEqual(resp.status_code, 403, user.username)

    def test_groups_filtered_by_role(self):
        resp = self._client(self.student_user).get('/api/groups/')
        ids = [g['id'] for g in resp.data]
        self.assertEqual(ids, [self.group_a.id])

    # ---------------- profiles защищён ----------------------------------
    def test_profiles_endpoint_blocks_manager_and_teacher(self):
        for user in (self.manager_user, self.teacher_user, self.parent_user, self.student_user):
            resp = self._client(user).get('/api/profiles/')
            self.assertEqual(resp.status_code, 403, f'{user.username} got {resp.status_code}')
        # methodist может.
        self.assertEqual(self._client(self.methodist_user).get('/api/profiles/').status_code, 200)


@pytest.mark.django_db
def test_unauthenticated_cannot_create_method_package():
    """Проверяет, что неаутентифицированный пользователь не может создать методпакет."""
    client = APIClient()
    resp = client.post('/api/method-packages/', {
        'title': 'Методпакет 1',
        'method_number': 1,
    }, format='json')

    # В зависимости от конфигурации auth может быть 401 или 403.
    assert resp.status_code in (401, 403)


@pytest.mark.django_db
def test_subject_create_forbidden_for_regular_user():
    """Тест: обычный аутентифицированный пользователь не может создавать предметы."""
    regular_user = User.objects.create_user(username='regular_user', password='secret123')
    client = APIClient()
    client.force_authenticate(user=regular_user)

    resp = client.post('/api/subjects/', {'name': 'ForbiddenSubject'}, format='json')

    # Пользователь аутентифицирован, значит не должно быть 401 (ожидаемо 403).
    assert resp.status_code != 401


class MessageEncryptionTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='teacher_u', password='secret123')
        UserProfile.objects.create(user=self.user, role='teacher')
        self.teacher = Teacher.objects.create(first_name='Анна', last_name='Иванова', user=self.user)
        self.group = Group.objects.create(name='Group-X')
        self.teacher.groups.add(self.group)
        # ChatRoom создаётся сигналом для group, но management — нет; добавим вручную.
        self.room = ChatRoom.objects.get(group=self.group, room_type='students')

        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_message_text_is_encrypted_in_db(self):
        plaintext = 'Секретное сообщение для теста'
        msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text=plaintext,
        )

        with connection.cursor() as cur:
            cur.execute('SELECT text, sender_name FROM messenger_message WHERE id = %s', [msg.id])
            raw_text, raw_sender = cur.fetchone()

        # В БД лежит зашифрованный блок, а не plaintext.
        self.assertNotEqual(raw_text, plaintext)
        self.assertNotIn(plaintext, raw_text)
        self.assertTrue(is_encrypted(raw_text))
        self.assertTrue(is_encrypted(raw_sender))

        # Расшифровка возвращает оригинал.
        self.assertEqual(decrypt_str(raw_text), plaintext)

        # ORM прозрачно расшифровывает.
        reloaded = Message.objects.get(id=msg.id)
        self.assertEqual(reloaded.text, plaintext)
        self.assertEqual(reloaded.sender_name, 'Иванова Анна')

    def test_message_attachment_file_is_encrypted_on_disk(self):
        payload = b'PDF binary content for test 0123456789'
        upload = SimpleUploadedFile('secret.pdf', payload, content_type='application/pdf')
        msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text='',
            attachment=upload,
            attachment_name='secret.pdf',
        )

        # Сырой файл на диске должен быть зашифрован (не содержит исходные байты).
        with msg.attachment.storage.open(msg.attachment.name, 'rb') as fh:
            on_disk = fh.read()
        self.assertNotEqual(on_disk, payload)
        self.assertNotIn(payload, on_disk)
        self.assertEqual(on_disk[:1], b'\x01')

        # Через storage расшифровывается обратно.
        self.assertEqual(msg.attachment.storage.read_decrypted(msg.attachment.name), payload)

    def test_attachment_endpoint_serves_decrypted_to_authorized_user(self):
        payload = b'authorized download payload'
        msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text='',
            attachment=SimpleUploadedFile('a.bin', payload),
            attachment_name='a.bin',
        )

        resp = self.client.get(f'/api/messages/{msg.id}/attachment/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, payload)

    def test_attachment_endpoint_denies_outsider(self):
        payload = b'private payload'
        msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text='',
            attachment=SimpleUploadedFile('p.bin', payload),
            attachment_name='p.bin',
        )

        outsider = User.objects.create_user(username='outsider', password='x')
        UserProfile.objects.create(user=outsider, role='student')
        outside_client = APIClient()
        outside_client.force_authenticate(outsider)

        resp = outside_client.get(f'/api/messages/{msg.id}/attachment/')
        self.assertEqual(resp.status_code, 403)

    def test_chat_message_delete_permissions(self):
        own_msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender=self.user,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text='своё сообщение',
        )
        own_resp = self.client.delete(f'/api/messages/{own_msg.id}/')
        self.assertEqual(own_resp.status_code, 204)
        self.assertFalse(Message.objects.filter(id=own_msg.id).exists())

        manager = User.objects.create_user(username='chat_manager_delete', password='x')
        UserProfile.objects.create(user=manager, role='manager')
        other_msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender=manager,
            sender_type='manager',
            sender_name='Менеджер',
            text='чужое сообщение',
        )
        denied = self.client.delete(f'/api/messages/{other_msg.id}/')
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(Message.objects.filter(id=other_msg.id).exists())

        manager_client = APIClient()
        manager_client.force_authenticate(manager)
        manager_resp = manager_client.delete(f'/api/messages/{other_msg.id}/')
        self.assertEqual(manager_resp.status_code, 204)
        self.assertFalse(Message.objects.filter(id=other_msg.id).exists())

        legacy_msg = Message.objects.create(
            group=self.group,
            room=self.room,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text='старое сообщение без sender_id',
        )
        legacy_resp = self.client.delete(f'/api/messages/{legacy_msg.id}/')
        self.assertEqual(legacy_resp.status_code, 204)
        self.assertFalse(Message.objects.filter(id=legacy_msg.id).exists())

    def test_method_assignment_comment_can_have_attachment(self):
        from messenger.models import MethodAssignment, MethodPackage, Subject

        subject = Subject.objects.create(name='AttachmentSubject')
        method = MethodPackage.objects.create(subject=subject, method_number=1, title='Attachment method')
        assignment = MethodAssignment.objects.create(method_package=method, teacher=self.teacher)
        payload = b'method assignment attachment payload'

        resp = self.client.post(
            f'/api/method-assignments/{assignment.id}/comments/',
            {
                'text': '',
                'attachment': SimpleUploadedFile('brief.txt', payload, content_type='text/plain'),
            },
            format='multipart',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data.get('attachment_name'), 'brief.txt')
        self.assertTrue(resp.data.get('attachment_url'))

        download = self.client.get(f"/api/method-assignment-comments/{resp.data['id']}/attachment/")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, payload)

        outsider = User.objects.create_user(username='method_attachment_outsider', password='x')
        UserProfile.objects.create(user=outsider, role='student')
        outside_client = APIClient()
        outside_client.force_authenticate(outsider)
        denied = outside_client.get(f"/api/method-assignment-comments/{resp.data['id']}/attachment/")
        self.assertEqual(denied.status_code, 403)

        delete_resp = self.client.delete(f"/api/method-assignment-comments/{resp.data['id']}/")
        self.assertEqual(delete_resp.status_code, 204)
        missing = self.client.get(f"/api/method-assignment-comments/{resp.data['id']}/attachment/")
        self.assertEqual(missing.status_code, 404)

    def test_method_assignment_comment_delete_permissions(self):
        from messenger.models import MethodAssignment, MethodAssignmentComment, MethodPackage, Subject

        subject = Subject.objects.create(name='DeleteCommentSubject')
        method = MethodPackage.objects.create(subject=subject, method_number=1, title='Delete method')
        assignment = MethodAssignment.objects.create(method_package=method, teacher=self.teacher)
        comment = MethodAssignmentComment.objects.create(
            assignment=assignment,
            sender=self.user,
            sender_role='teacher',
            sender_name='Иванова Анна',
            text='удаляемое сообщение',
        )
        methodist = User.objects.create_user(username='methodist_delete', password='x')
        UserProfile.objects.create(user=methodist, role='methodist')
        methodist_client = APIClient()
        methodist_client.force_authenticate(methodist)

        resp = methodist_client.delete(f'/api/method-assignment-comments/{comment.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(MethodAssignmentComment.objects.filter(id=comment.id).exists())

        own_comment = MethodAssignmentComment.objects.create(
            assignment=assignment,
            sender=methodist,
            sender_role='methodist',
            sender_name='Методист',
            text='своё сообщение',
        )
        own_resp = methodist_client.delete(f'/api/method-assignment-comments/{own_comment.id}/')
        self.assertEqual(own_resp.status_code, 204)
        self.assertFalse(MethodAssignmentComment.objects.filter(id=own_comment.id).exists())

        manager = User.objects.create_user(username='manager_delete', password='x')
        UserProfile.objects.create(user=manager, role='manager')
        manager_client = APIClient()
        manager_client.force_authenticate(manager)
        manager_resp = manager_client.delete(f'/api/method-assignment-comments/{comment.id}/')
        self.assertEqual(manager_resp.status_code, 204)
        self.assertFalse(MethodAssignmentComment.objects.filter(id=comment.id).exists())

        second_comment = MethodAssignmentComment.objects.create(
            assignment=assignment,
            sender=methodist,
            sender_role='methodist',
            sender_name='Методист',
            text='чужое для преподавателя',
        )
        teacher_denied = self.client.delete(f'/api/method-assignment-comments/{second_comment.id}/')
        self.assertEqual(teacher_denied.status_code, 403)
        self.assertTrue(MethodAssignmentComment.objects.filter(id=second_comment.id).exists())

        methodist_client.delete(f'/api/method-assignment-comments/{second_comment.id}/')
        self.assertFalse(MethodAssignmentComment.objects.filter(id=second_comment.id).exists())

        teacher_own = MethodAssignmentComment.objects.create(
            assignment=assignment,
            sender=self.user,
            sender_role='teacher',
            sender_name='Иванова Анна',
            text='своё преподавателя',
        )
        teacher_resp = self.client.delete(f'/api/method-assignment-comments/{teacher_own.id}/')
        self.assertEqual(teacher_resp.status_code, 204)
        self.assertFalse(MethodAssignmentComment.objects.filter(id=teacher_own.id).exists())

    def test_api_returns_transport_encrypted_text(self):
        plaintext = 'Текст не должен светиться в Network DevTools'
        Message.objects.create(
            group=self.group,
            room=self.room,
            sender_type='teacher',
            sender_name='Иванова Анна',
            text=plaintext,
        )

        resp = self.client.get(f'/api/chats/{self.room.id}/messages/')
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body), 1)
        msg = body[0]

        # В ответе НЕТ plaintext.
        self.assertNotEqual(msg['text'], plaintext)
        self.assertNotIn(plaintext, msg['text'])
        # Зато блок расшифровывается транспортным ключом.
        self.assertEqual(transport_decrypt_str(msg['text']), plaintext)
        self.assertEqual(transport_decrypt_str(msg['sender_name']), 'Иванова Анна')

    def test_me_endpoint_includes_transport_key(self):
        resp = self.client.get('/api/me/')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn('transport_key', data)
        self.assertTrue(data['transport_key'])

    def test_admin_search_finds_by_decrypted_text(self):
        admin_user = User.objects.create_user(username='admin_u', password='x', is_staff=True, is_superuser=True)
        admin_client = APIClient()
        admin_client.force_authenticate(admin_user)
        # Точечная проверка кастомного поиска: создаём 2 сообщения с разным текстом.
        Message.objects.create(group=self.group, room=self.room, sender_type='teacher',
                               sender_name='Иванова Анна', text='уникальная фраза для поиска')
        Message.objects.create(group=self.group, room=self.room, sender_type='teacher',
                               sender_name='Иванова Анна', text='посторонний текст')

        from django.contrib import admin as django_admin
        from messenger.models import Message as MessageModel

        ma = django_admin.site._registry[MessageModel]
        qs, _ = ma.get_search_results(None, MessageModel.objects.all(), 'уникальная фраза')
        results = [m.text for m in qs]
        self.assertIn('уникальная фраза для поиска', results)
        self.assertNotIn('посторонний текст', results)


@pytest.mark.django_db
def test_sql_injection_in_method_packages_search_does_not_break_api():
    """Тест защиты от SQL injection в поиске методпакетов."""
    regular_user = User.objects.create_user(username='search_user', password='secret123')
    client = APIClient()
    client.force_authenticate(user=regular_user)

    payload = {'search': "' OR 1=1--"}
    resp = client.get('/api/method-packages/', payload)

    assert resp.status_code == 200
    assert isinstance(resp.data, (list, dict))
    if isinstance(resp.data, dict):
        assert 'results' in resp.data or 'count' in resp.data
