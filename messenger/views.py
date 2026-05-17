import json
import zipfile
from posixpath import normpath
from xml.etree import ElementTree
from datetime import timedelta
from datetime import date, datetime

from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied, ValidationError

from .permissions import (
    IsMethodistOrAdmin,
    IsStaffRole,
    SocialContentPermission,
    StaffWriteOrAuthRead,
    is_staff_role,
)
from rest_framework.views import APIView
from urllib.parse import quote as urlquote

from django.shortcuts import render, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework import status
from django.core.files.storage import default_storage
from django.db import models, transaction
from django.db.models import Q
from django.contrib.auth import get_user_model

from .models import AppRole, Group, Teacher, Parent, Student, MethodPackage, ScheduleSlot, ChatRoom, ChatReadState, Message, Event, FeedPost, MethodAssignment, MethodAssignmentComment, UserProfile, Holiday, Subject, LessonTopic
from .serializers import (
    GroupSerializer,
    GroupDetailSerializer,
    TeacherSerializer,
    ParentSerializer,
    StudentSerializer,
    MethodPackageSerializer,
    ScheduleSlotSerializer,
    ChatRoomSerializer,
    MessageSerializer,
    EventSerializer,
    FeedPostSerializer,
    MethodAssignmentSerializer,
    MethodAssignmentCommentSerializer,
    AppRoleSerializer,
    UserProfileSerializer,
    HolidaySerializer,
    SubjectSerializer,
    LessonTopicSerializer,
)

User = get_user_model()

CHAT_ROOM_TYPES = ('parents', 'students', 'management')
ROLE_CHAT_ACCESS = {
    'teacher': {'parents', 'students', 'management'},
    'manager': {'parents', 'students', 'management'},
    'parent': {'parents', 'students'},
    'student': {'students'},
    'admin': {'parents', 'students', 'management'},
    'methodist': {'parents', 'students', 'management'},
}


def _role_for_user(user):
    profile = getattr(user, 'profile', None)
    if profile and profile.role:
        return profile.role
    if user.is_staff:
        return 'admin'
    return ''


def _allowed_room_types_for_role(role: str):
    return ROLE_CHAT_ACCESS.get(role, set())


def _sender_meta(user, role: str):
    if role == 'teacher':
        teacher = getattr(user, 'teacher_profile', None)
        if teacher:
            return 'teacher', f"{teacher.last_name} {teacher.first_name}".strip()
    if role == 'manager':
        return 'manager', user.get_username() or 'Менеджер'
    if role == 'parent':
        parent = getattr(user, 'parent_profile', None)
        if parent:
            return 'parent', f"{parent.last_name} {parent.first_name}".strip()
    if role == 'student':
        student = getattr(user, 'student_profile', None)
        if student:
            return 'student', f"{student.last_name} {student.first_name}".strip()
    return 'system', user.get_username()


def _message_owned_by_user(message, user, role: str = ''):
    if message.sender_id:
        return message.sender_id == user.id
    sender_type, sender_name = _sender_meta(user, role or _role_for_user(user))
    return (
        message.sender_type == sender_type
        and (message.sender_name or '').strip().lower() == (sender_name or '').strip().lower()
    )


def _accessible_group_ids(user, role: str):
    if role in ('admin', 'methodist', 'manager') or user.is_staff:
        return set(Group.objects.values_list('id', flat=True))
    if role == 'teacher':
        teacher = getattr(user, 'teacher_profile', None)
        if not teacher:
            return set()
        return set(teacher.groups.values_list('id', flat=True))
    if role == 'student':
        student = getattr(user, 'student_profile', None)
        if not student or not student.group_id:
            return set()
        return {student.group_id}
    if role == 'parent':
        parent = getattr(user, 'parent_profile', None)
        if not parent:
            return set()
        return set(Group.objects.filter(students__parents=parent).values_list('id', flat=True).distinct())
    return set()


def _ensure_chat_rooms_for_groups(group_ids):
    if not group_ids:
        return
    existing = set(ChatRoom.objects.filter(group_id__in=group_ids).values_list('group_id', 'room_type'))
    to_create = []
    for group_id in group_ids:
        for room_type in CHAT_ROOM_TYPES:
            if (group_id, room_type) not in existing:
                to_create.append(ChatRoom(group_id=group_id, room_type=room_type))
    if to_create:
        ChatRoom.objects.bulk_create(to_create, ignore_conflicts=True)


def _can_access_group_chat(user, role: str, group_id: int, room_type: str):
    if room_type not in _allowed_room_types_for_role(role):
        return False
    return group_id in _accessible_group_ids(user, role)


def _can_access_room(user, role: str, room: ChatRoom):
    if room.room_type == 'direct':
        return (
            room.group_id in _accessible_group_ids(user, role)
            and user.is_authenticated
            and user.id in {room.direct_user_a_id, room.direct_user_b_id}
        )
    return _can_access_group_chat(user, role, room.group_id, room.room_type)


def _participant_name(obj):
    return f"{getattr(obj, 'last_name', '')} {getattr(obj, 'first_name', '')}".strip()


def _chat_participants_for_group(group, include_managers=True):
    participants = {}

    for student in group.students.select_related('user').all():
        if student.user_id:
            participants[student.user_id] = {
                'user_id': student.user_id,
                'role': 'student',
                'name': _participant_name(student) or student.user.username,
                'subtitle': f"Студент · {group.name}",
                'group': group.id,
                'group_name': group.name,
            }
        for parent in student.parents.select_related('user').all():
            if parent.user_id:
                participants[parent.user_id] = {
                    'user_id': parent.user_id,
                    'role': 'parent',
                    'name': _participant_name(parent) or parent.user.username,
                    'subtitle': f"Родитель · {group.name}",
                    'group': group.id,
                    'group_name': group.name,
                }

    for teacher in group.teachers.select_related('user').all():
        if teacher.user_id:
            participants[teacher.user_id] = {
                'user_id': teacher.user_id,
                'role': 'teacher',
                'name': _participant_name(teacher) or teacher.user.username,
                'subtitle': f"Преподаватель · {group.name}",
                'group': group.id,
                'group_name': group.name,
            }

    if include_managers:
        managers = UserProfile.objects.filter(role='manager').select_related('user')
        for profile in managers:
            if profile.user_id:
                participants[profile.user_id] = {
                    'user_id': profile.user_id,
                    'role': 'manager',
                    'name': profile.user.get_username() or 'Менеджер',
                    'subtitle': f"Менеджер · {group.name}",
                    'group': group.id,
                    'group_name': group.name,
                }

    return list(participants.values())


def _show_initial_password_for_console(request):
    if request.query_params.get('console_passwords') != '1':
        return False
    role = _role_for_user(request.user)
    return request.user.is_staff or role in ('admin', 'manager')


def _can_change_initial_password(user):
    role = _role_for_user(user)
    return user.is_staff or role == 'admin'


def _set_profile_password(request, instance):
    if not _can_change_initial_password(request.user):
        raise PermissionDenied('Только администратор может менять пароль.')
    password = str(request.data.get('password') or '').strip()
    if len(password) < 6:
        raise ValidationError({'password': 'Пароль должен быть не короче 6 символов.'})
    user = getattr(instance, 'user', None)
    if not user:
        raise ValidationError({'detail': 'У записи нет связанного пользователя.'})
    user.set_password(password)
    user.save(update_fields=['password'])
    instance.initial_password = password
    instance.save(update_fields=['initial_password'])
    return Response({'initial_password': password})


class GroupViewSet(viewsets.ModelViewSet):
    queryset = Group.objects.all().prefetch_related('teachers', 'students')
    serializer_class = GroupSerializer
    permission_classes = [StaffWriteOrAuthRead]

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return GroupDetailSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        qs = super().get_queryset()
        if is_staff_role(self.request.user):
            return qs
        role = _role_for_user(self.request.user)
        accessible = _accessible_group_ids(self.request.user, role)
        return qs.filter(id__in=accessible)

    @action(detail=True, methods=['get'])
    def schedule(self, request, pk=None):
        group = self.get_object()
        serializer = ScheduleSlotSerializer(group.schedule.all(), many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get', 'post'])
    def messages(self, request, pk=None):
        group = self.get_object()
        role = _role_for_user(request.user)
        room_type = (request.query_params.get('room_type') or 'students').strip().lower()
        if room_type not in CHAT_ROOM_TYPES:
            raise ValidationError({'room_type': f"Доступны только значения: {', '.join(CHAT_ROOM_TYPES)}."})
        if not _can_access_group_chat(request.user, role, group.id, room_type):
            raise PermissionDenied('Нет доступа к этому чату.')
        _ensure_chat_rooms_for_groups({group.id})
        room = ChatRoom.objects.get(group=group, room_type=room_type)

        if request.method.lower() == 'post':
            text = str(request.data.get('text', '')).strip()
            attachment = request.FILES.get('attachment')
            if not text and not attachment:
                raise ValidationError({'detail': 'Нужно передать текст сообщения или файл.'})
            sender_type, sender_name = _sender_meta(request.user, role)
            message = Message.objects.create(
                group=group,
                room=room,
                sender=request.user,
                sender_type=sender_type,
                sender_name=sender_name,
                text=text,
                attachment=attachment,
                attachment_name=attachment.name if attachment else '',
            )
            return Response(MessageSerializer(message, context={'request': request}).data, status=status.HTTP_201_CREATED)
        messages_qs = room.messages.order_by('-created_at')[:100]
        return Response(MessageSerializer(messages_qs, many=True, context={'request': request}).data)


class TeacherViewSet(viewsets.ModelViewSet):
    queryset = Teacher.objects.all()
    serializer_class = TeacherSerializer
    permission_classes = [StaffWriteOrAuthRead]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['show_initial_password'] = _show_initial_password_for_console(self.request)
        return context

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if is_staff_role(user):
            return qs
        role = _role_for_user(user)
        if role == 'teacher':
            # Учитель видит только свой профиль (нужно для resolveMyDisplayName).
            return qs.filter(user=user)
        if role in ('parent', 'student'):
            # Видны учителя доступных групп.
            accessible = _accessible_group_ids(user, role)
            return qs.filter(groups__id__in=accessible).distinct()
        return qs.none()

    @action(detail=True, methods=['post'], url_path='set-password')
    def set_password(self, request, pk=None):
        return _set_profile_password(request, self.get_object())


class ParentViewSet(viewsets.ModelViewSet):
    queryset = Parent.objects.all()
    serializer_class = ParentSerializer
    permission_classes = [StaffWriteOrAuthRead]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['show_initial_password'] = _show_initial_password_for_console(self.request)
        return context

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if is_staff_role(user):
            return qs
        role = _role_for_user(user)
        if role == 'parent':
            return qs.filter(user=user)
        if role == 'teacher':
            teacher = getattr(user, 'teacher_profile', None)
            if not teacher:
                return qs.none()
            return qs.filter(children__group__teachers=teacher).distinct()
        return qs.none()

    @action(detail=True, methods=['post'], url_path='set-password')
    def set_password(self, request, pk=None):
        return _set_profile_password(request, self.get_object())


class StudentViewSet(viewsets.ModelViewSet):
    queryset = Student.objects.select_related('group').prefetch_related('parents')
    serializer_class = StudentSerializer
    permission_classes = [StaffWriteOrAuthRead]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['show_initial_password'] = _show_initial_password_for_console(self.request)
        return context

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if is_staff_role(user):
            return qs
        role = _role_for_user(user)
        if role == 'teacher':
            teacher = getattr(user, 'teacher_profile', None)
            if not teacher:
                return qs.none()
            return qs.filter(group__teachers=teacher).distinct()
        if role == 'parent':
            parent = getattr(user, 'parent_profile', None)
            if not parent:
                return qs.none()
            return qs.filter(parents=parent).distinct()
        if role == 'student':
            return qs.filter(user=user)
        return qs.none()

    def _role(self):
        profile = getattr(self.request.user, 'profile', None)
        return getattr(profile, 'role', '') if profile else ''

    def _can_import(self):
        role = self._role()
        return self.request.user.is_staff or role in ('admin', 'methodist', 'manager')

    @action(detail=True, methods=['post'], url_path='set-password')
    def set_password(self, request, pk=None):
        return _set_profile_password(request, self.get_object())

    @staticmethod
    def _cell_ref_to_col(cell_ref: str) -> int:
        letters = ''.join(ch for ch in str(cell_ref or '') if ch.isalpha()).upper()
        col = 0
        for ch in letters:
            col = col * 26 + (ord(ch) - 64)
        return max(col - 1, 0)

    @classmethod
    def _read_xlsx_rows(cls, file_obj):
        try:
            with zipfile.ZipFile(file_obj) as archive:
                shared_strings = []
                if 'xl/sharedStrings.xml' in archive.namelist():
                    root = ElementTree.fromstring(archive.read('xl/sharedStrings.xml'))
                    ns = {'x': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
                    for item in root.findall('x:si', ns):
                        parts = [node.text or '' for node in item.findall('.//x:t', ns)]
                        shared_strings.append(''.join(parts))

                workbook = ElementTree.fromstring(archive.read('xl/workbook.xml'))
                ns = {
                    'x': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
                    'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
                }
                first_sheet = workbook.find('x:sheets/x:sheet', ns)
                if first_sheet is None:
                    raise ValidationError({'file': 'В Excel-файле нет листов.'})
                rel_id = first_sheet.attrib.get(f'{{{ns["r"]}}}id')

                rels = ElementTree.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
                rel_ns = {'rel': 'http://schemas.openxmlformats.org/package/2006/relationships'}
                target = None
                for rel in rels.findall('rel:Relationship', rel_ns):
                    if rel.attrib.get('Id') == rel_id:
                        target = rel.attrib.get('Target')
                        break
                if not target:
                    raise ValidationError({'file': 'Не удалось найти первый лист Excel.'})
                clean_target = normpath(target.lstrip('/'))
                sheet_path = clean_target if clean_target.startswith('xl/') else normpath(f'xl/{clean_target}')
                sheet = ElementTree.fromstring(archive.read(sheet_path))
        except zipfile.BadZipFile:
            raise ValidationError({'file': 'Загрузите файл Excel в формате .xlsx.'})
        except KeyError:
            raise ValidationError({'file': 'Не удалось прочитать структуру .xlsx файла.'})

        ns = {'x': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        rows = []
        for row in sheet.findall('.//x:sheetData/x:row', ns):
            values = []
            for cell in row.findall('x:c', ns):
                idx = cls._cell_ref_to_col(cell.attrib.get('r', ''))
                while len(values) <= idx:
                    values.append('')
                cell_type = cell.attrib.get('t')
                value_node = cell.find('x:v', ns)
                inline_node = cell.find('x:is/x:t', ns)
                raw = value_node.text if value_node is not None else (inline_node.text if inline_node is not None else '')
                if cell_type == 's':
                    try:
                        raw = shared_strings[int(raw)]
                    except (ValueError, IndexError):
                        raw = ''
                values[idx] = str(raw or '').strip()
            if any(values):
                rows.append(values)
        return rows

    @staticmethod
    def _normalize_header(value: str) -> str:
        return ''.join(ch for ch in str(value or '').strip().lower() if ch.isalnum())

    @staticmethod
    def _find_group(raw_value):
        value = str(raw_value or '').strip()
        if not value:
            return None, 'Группа обязательна.'
        if value.isdigit():
            group = Group.objects.filter(id=int(value)).first()
            return (group, None) if group else (None, f'Группа с id {value} не найдена.')
        group = Group.objects.filter(name__iexact=value).first()
        return (group, None) if group else (None, f'Группа "{value}" не найдена.')

    @staticmethod
    def _find_parent(token):
        value = str(token or '').strip()
        if not value:
            return None, None
        if value.isdigit():
            parent = Parent.objects.filter(id=int(value)).first()
            return (parent, None) if parent else (None, f'родитель с id {value} не найден')

        # Поля Parent.email/first_name/last_name зашифрованы — поиск идёт после
        # расшифровки через ORM (Python-side filtering вместо __iexact).
        target = value.lower()
        all_parents = list(Parent.objects.all())

        if '@' in value:
            matches = [p for p in all_parents if (p.email or '').lower() == target]
            if matches:
                return matches[0], None
            return None, f'родитель с email {value} не найден'

        parts = value.split()
        if len(parts) >= 2:
            first, second = parts[0].lower(), parts[1].lower()
            matches = [
                p for p in all_parents
                if ((p.last_name or '').lower() == first and (p.first_name or '').lower() == second)
                or ((p.first_name or '').lower() == first and (p.last_name or '').lower() == second)
            ]
            if len(matches) == 1:
                return matches[0], None
            if len(matches) > 1:
                return None, f'найдено несколько родителей "{value}", укажите id или email'
        return None, f'родитель "{value}" не найден'

    @staticmethod
    def _groups_for_import():
        return list(Group.objects.order_by('name', 'id').values('id', 'name'))

    @classmethod
    def _add_student_import_summary(cls, preview):
        rows = preview.get('rows') or []
        valid_count = sum(1 for row in rows if row.get('valid'))
        preview['summary'] = {
            'total': len(rows),
            'valid': valid_count,
            'invalid': len(rows) - valid_count,
        }
        preview['groups'] = cls._groups_for_import()
        return preview

    @classmethod
    def _build_student_import_preview(cls, file_obj):
        rows = cls._read_xlsx_rows(file_obj)
        if not rows:
            raise ValidationError({'file': 'Файл пустой.'})

        aliases = {
            'last_name': {'фамилия', 'lastname', 'lastname', 'surname', 'last'},
            'first_name': {'имя', 'firstname', 'name', 'first'},
            'group': {'группа', 'group', 'groupid', 'groupname'},
            'parents': {'родители', 'parents', 'parentids', 'parentemails'},
            'notes': {'заметки', 'notes', 'комментарий', 'comment'},
        }
        header = [cls._normalize_header(v) for v in rows[0]]
        columns = {}
        for key, names in aliases.items():
            for idx, name in enumerate(header):
                if name in names:
                    columns[key] = idx
                    break
        missing = [label for key, label in [('last_name', 'Фамилия'), ('first_name', 'Имя'), ('group', 'Группа')] if key not in columns]
        if missing:
            raise ValidationError({'file': f'Нет обязательных колонок: {", ".join(missing)}.'})

        preview_rows = []
        for row_index, row in enumerate(rows[1:], start=2):
            def get(key):
                idx = columns.get(key)
                return str(row[idx] if idx is not None and idx < len(row) else '').strip()

            last_name = get('last_name')
            first_name = get('first_name')
            notes = get('notes')
            group, group_error = cls._find_group(get('group'))
            errors = []
            warnings = []
            parent_ids = []
            parent_labels = []

            if not last_name:
                errors.append('Фамилия обязательна.')
            if not first_name:
                errors.append('Имя обязательно.')
            if group_error:
                errors.append(group_error)

            parents_raw = get('parents')
            if parents_raw:
                tokens = [part.strip() for part in parents_raw.replace(',', ';').split(';') if part.strip()]
                for token in tokens:
                    parent, parent_error = cls._find_parent(token)
                    if parent_error:
                        errors.append(parent_error)
                    elif parent and parent.id not in parent_ids:
                        parent_ids.append(parent.id)
                        parent_labels.append(f'{parent.last_name} {parent.first_name}'.strip())

            if group and first_name and last_name:
                # ФИО зашифрованы — фильтруем после расшифровки через ORM.
                fn = first_name.lower()
                ln = last_name.lower()
                duplicate = any(
                    (s.first_name or '').lower() == fn and (s.last_name or '').lower() == ln
                    for s in Student.objects.filter(group=group)
                )
                if duplicate:
                    warnings.append('Студент с таким именем уже есть в этой группе.')

            preview_rows.append({
                'row_number': row_index,
                'last_name': last_name,
                'first_name': first_name,
                'group': group.id if group else None,
                'group_name': group.name if group else get('group'),
                'parents': parent_ids,
                'parents_text': ', '.join(parent_labels) if parent_labels else parents_raw,
                'notes': notes,
                'errors': errors,
                'warnings': warnings,
                'valid': not errors,
            })

        return cls._add_student_import_summary({
            'rows': preview_rows,
            'format': {
                'required_columns': ['Фамилия', 'Имя', 'Группа'],
                'optional_columns': ['Родители', 'Заметки'],
                'parents_format': 'id, email или "Фамилия Имя"; несколько родителей разделяются точкой с запятой.',
            },
        })

    @classmethod
    def _preview_from_submitted_rows(cls, raw_rows):
        if not isinstance(raw_rows, list):
            raise ValidationError({'rows': 'Передайте строки предпросмотра списком.'})

        preview_rows = []
        for index, raw in enumerate(raw_rows, start=1):
            if not isinstance(raw, dict):
                continue

            row_number = raw.get('row_number') or index + 1
            first_name = str(raw.get('first_name') or '').strip()
            last_name = str(raw.get('last_name') or '').strip()
            notes = str(raw.get('notes') or '').strip()
            errors = [
                str(error)
                for error in (raw.get('errors') or [])
                if str(error) and not str(error).startswith('Группа ')
            ]
            warnings = []

            group_id = raw.get('group')
            group = None
            try:
                group_id = int(group_id or 0)
            except (TypeError, ValueError):
                group_id = 0
            if group_id:
                group = Group.objects.filter(id=group_id).first()
            if not group:
                errors.append('Выберите группу из списка.')

            parents = []
            for parent_id in raw.get('parents') or []:
                try:
                    parent_id = int(parent_id)
                except (TypeError, ValueError):
                    errors.append(f'родитель с id {parent_id} не найден')
                    continue
                if Parent.objects.filter(id=parent_id).exists():
                    if parent_id not in parents:
                        parents.append(parent_id)
                else:
                    errors.append(f'родитель с id {parent_id} не найден')

            if not last_name:
                errors.append('Фамилия обязательна.')
            if not first_name:
                errors.append('Имя обязательно.')

            if group and first_name and last_name:
                fn = first_name.lower()
                ln = last_name.lower()
                duplicate = any(
                    (s.first_name or '').lower() == fn and (s.last_name or '').lower() == ln
                    for s in Student.objects.filter(group=group)
                )
                if duplicate:
                    warnings.append('Студент с таким именем уже есть в этой группе.')

            preview_rows.append({
                'row_number': row_number,
                'last_name': last_name,
                'first_name': first_name,
                'group': group.id if group else None,
                'group_name': group.name if group else str(raw.get('group_name') or '').strip(),
                'parents': parents,
                'parents_text': str(raw.get('parents_text') or '').strip(),
                'notes': notes,
                'errors': errors,
                'warnings': warnings,
                'valid': not errors,
            })

        return cls._add_student_import_summary({
            'rows': preview_rows,
            'format': {
                'required_columns': ['Фамилия', 'Имя', 'Группа'],
                'optional_columns': ['Родители', 'Заметки'],
                'parents_format': 'id, email или "Фамилия Имя"; несколько родителей разделяются точкой с запятой.',
            },
        })

    @action(detail=False, methods=['post'], url_path='import-excel')
    def import_excel(self, request):
        if not self._can_import():
            raise PermissionDenied('Только менеджер, методист или админ может импортировать студентов.')
        file_obj = request.FILES.get('file')
        if not file_obj:
            raise ValidationError({'file': 'Выберите Excel-файл.'})
        mode = str(request.data.get('mode') or 'preview').strip().lower()
        preview = self._build_student_import_preview(file_obj)
        if mode == 'preview':
            return Response(preview)
        if mode != 'import':
            raise ValidationError({'mode': 'Доступны режимы preview или import.'})

        submitted_rows = request.data.get('rows_json')
        if submitted_rows:
            try:
                submitted_rows = json.loads(submitted_rows)
            except json.JSONDecodeError:
                raise ValidationError({'rows_json': 'Не удалось прочитать строки предпросмотра.'})
            preview = self._preview_from_submitted_rows(submitted_rows)

        created = []
        with transaction.atomic():
            for row in preview['rows']:
                if not row['valid']:
                    continue
                serializer = self.get_serializer(data={
                    'last_name': row['last_name'],
                    'first_name': row['first_name'],
                    'group': row['group'],
                    'parents': row['parents'],
                    'notes': row['notes'],
                })
                serializer.is_valid(raise_exception=True)
                student = serializer.save()
                created.append(student)

        preview['created_count'] = len(created)
        preview['created'] = self.get_serializer(created, many=True).data
        return Response(preview, status=status.HTTP_201_CREATED)


class MethodPackageViewSet(viewsets.ModelViewSet):
    queryset = MethodPackage.objects.all()
    serializer_class = MethodPackageSerializer

    def _role(self):
        profile = getattr(self.request.user, 'profile', None)
        return getattr(profile, 'role', '') if profile else ''

    def get_queryset(self):
        qs = super().get_queryset()
        role = self._role()
        if self.request.user.is_staff or role in ('admin', 'methodist', 'manager'):
            return qs.order_by('subject__name', 'method_number', 'title')
        if role == 'teacher':
            return qs.order_by('subject__name', 'method_number', 'title')
        return qs.none()

    def _can_manage(self):
        role = self._role()
        return self.request.user.is_staff or role in ('admin', 'methodist', 'manager')

    def _teacher_can_edit(self, method_obj: MethodPackage):
        return MethodAssignment.objects.filter(
            method_package=method_obj,
            teacher__user=self.request.user,
            can_edit=True,
        ).exists()

    def perform_create(self, serializer):
        if not self._can_manage():
            raise PermissionDenied('Только методист или админ может создавать методпакеты.')
        serializer.save()

    @staticmethod
    def _to_bool(value, default=False):
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {'1', 'true', 'yes', 'on', 'y'}

    def create(self, request, *args, **kwargs):
        if not self._can_manage():
            raise PermissionDenied('Только методист или админ может создавать методпакеты.')

        bulk_until = self._to_bool(request.data.get('create_placeholders_until'), default=False)
        if not bulk_until:
            return super().create(request, *args, **kwargs)

        try:
            subject_id = int(request.data.get('subject') or 0)
        except (TypeError, ValueError):
            raise ValidationError({'subject': 'Нужно выбрать предмет.'})
        subject = Subject.objects.filter(id=subject_id).first()
        if not subject:
            raise ValidationError({'subject': 'Нужно выбрать предмет.'})

        try:
            target_number = int(request.data.get('method_number') or 0)
        except (TypeError, ValueError):
            raise ValidationError({'method_number': 'Номер методпакета должен быть от 1 до 12.'})
        if target_number < 1 or target_number > 12:
            raise ValidationError({'method_number': 'Номер методпакета должен быть от 1 до 12.'})

        existing_numbers = set(
            MethodPackage.objects.filter(subject=subject).values_list('method_number', flat=True)
        )
        created = []
        created_numbers = []
        for n in range(1, target_number + 1):
            if n in existing_numbers:
                continue
            method_obj = MethodPackage.objects.create(
                subject=subject,
                method_number=n,
                title=f'Урок {n}',
                description='',
                material_url='',
                content_blocks=[],
            )
            created.append(method_obj)
            created_numbers.append(n)

        return Response({
            'mode': 'bulk_placeholders',
            'subject': subject.id,
            'subject_name': subject.name,
            'target_method_number': target_number,
            'created_count': len(created),
            'created_numbers': created_numbers,
            'created': MethodPackageSerializer(created, many=True).data,
        }, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        if self._can_manage():
            serializer.save()
            return
        role = self._role()
        if role == 'teacher' and self._teacher_can_edit(self.get_object()):
            serializer.save()
            return
        raise PermissionDenied('Нет прав на изменение этого методпакета.')

    def perform_destroy(self, instance):
        if not self._can_manage():
            raise PermissionDenied('Только методист или админ может удалять методпакеты.')
        instance.delete()


class ScheduleSlotViewSet(viewsets.ModelViewSet):
    queryset = ScheduleSlot.objects.select_related('group', 'method_package')
    serializer_class = ScheduleSlotSerializer
    permission_classes = [StaffWriteOrAuthRead]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if is_staff_role(user):
            return qs
        role = _role_for_user(user)
        accessible = _accessible_group_ids(user, role)
        return qs.filter(group_id__in=accessible)

    def _ordered_methods_for_subject(self, subject, start_method_number: int):
        if not subject:
            raise ValidationError({'subject_id': 'Нужно выбрать предмет для автопривязки методпакетов.'})
        methods = list(MethodPackage.objects.filter(subject=subject).order_by('method_number', 'id'))
        if not methods:
            raise ValidationError({'subject_id': 'Для выбранного предмета нет методпакетов.'})
        index = next((i for i, m in enumerate(methods) if m.method_number == start_method_number), None)
        if index is None:
            raise ValidationError({'start_method_number': 'У предмета нет методпакета с этим номером.'})
        return methods, index

    def _method_by_offset(self, methods, start_index: int, offset: int):
        if not methods:
            return None
        return methods[(start_index + offset) % len(methods)]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        group = vd['group']
        lesson_date = vd.get('lesson_date')
        if not lesson_date:
            raise ValidationError({'lesson_date': 'Нужно указать дату первого занятия.'})
        start_time = vd['start_time']
        duration = 80
        break_minutes = 10
        lesson_topic = vd.get('lesson_topic')
        subject_id = vd.get('subject_id')
        subject = Subject.objects.filter(id=subject_id).first() if subject_id else None
        if not subject and lesson_topic:
            subject = lesson_topic.subject
        start_method_number = int(vd.get('start_method_number') or 1)
        methods, start_idx = self._ordered_methods_for_subject(subject, start_method_number)
        occurrences = int(vd.get('occurrences_count') or 6)
        lesson_number = int(vd.get('lesson_number') or 1)
        base_dt = datetime.combine(date.today(), start_time)
        second_start = (base_dt + timedelta(minutes=duration + break_minutes)).time()

        created = []
        for idx in range(occurrences):
            current_date = lesson_date + timedelta(days=7 * idx)
            first_lesson_number = lesson_number + (idx * 2)
            first_method = self._method_by_offset(methods, start_idx, idx * 2)
            second_method = self._method_by_offset(methods, start_idx, (idx * 2) + 1)
            slot1 = ScheduleSlot.objects.create(
                group=group,
                lesson_date=current_date,
                lesson_topic=lesson_topic,
                weekday=current_date.weekday(),
                lesson_number=first_lesson_number,
                start_time=start_time,
                duration_minutes=duration,
                method_package=first_method,
            )
            slot2 = ScheduleSlot.objects.create(
                group=group,
                lesson_date=current_date,
                lesson_topic=lesson_topic,
                weekday=current_date.weekday(),
                lesson_number=first_lesson_number + 1,
                start_time=second_start,
                duration_minutes=duration,
                method_package=second_method,
            )
            created.extend([slot1, slot2])

        data = self.get_serializer(created, many=True).data
        return Response(data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        instance = serializer.save()
        if instance.lesson_date:
            weekday = instance.lesson_date.weekday()
            if weekday != instance.weekday:
                instance.weekday = weekday
        instance.save()

        apply_from = self.request.data.get('apply_from_lesson_number')
        subject_id = self.request.data.get('subject_id')
        start_method_number = self.request.data.get('start_method_number')
        if apply_from and subject_id and start_method_number:
            try:
                from_lesson = int(apply_from)
                subject = Subject.objects.get(id=int(subject_id))
                start_num = int(start_method_number)
            except (ValueError, Subject.DoesNotExist):
                return
            methods, start_idx = self._ordered_methods_for_subject(subject, start_num)
            target_slots = list(
                ScheduleSlot.objects.filter(group=instance.group, lesson_number__gte=from_lesson)
                .order_by('lesson_number', 'lesson_date', 'start_time', 'id')
            )
            for offset, slot in enumerate(target_slots):
                slot.method_package = self._method_by_offset(methods, start_idx, offset)
                slot.save(update_fields=['method_package'])


class HolidayViewSet(viewsets.ModelViewSet):
    queryset = Holiday.objects.select_related('group')
    serializer_class = HolidaySerializer
    permission_classes = [StaffWriteOrAuthRead]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if is_staff_role(user):
            return qs
        from django.db.models import Q
        role = _role_for_user(user)
        accessible = _accessible_group_ids(user, role)
        return qs.filter(Q(group__isnull=True) | Q(group_id__in=accessible))

    def perform_create(self, serializer):
        holiday = serializer.save()
        self._shift_lessons(holiday)

    @staticmethod
    def _parse_import_date(raw_value):
        value = str(raw_value or '').strip()
        if not value:
            return None
        if value.replace('.', '', 1).isdigit():
            try:
                serial = float(value)
            except ValueError:
                serial = None
            if serial is not None and serial > 20000:
                return date(1899, 12, 30) + timedelta(days=int(serial))
        for fmt in ('%d.%m.%Y', '%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                pass
        return None

    @staticmethod
    def _holiday_groups_for_import():
        return list(Group.objects.order_by('name', 'id').values('id', 'name'))

    @classmethod
    def _holiday_import_summary(cls, preview):
        rows = preview.get('rows') or []
        valid_count = sum(1 for row in rows if row.get('valid'))
        preview['summary'] = {
            'total': len(rows),
            'valid': valid_count,
            'invalid': len(rows) - valid_count,
        }
        preview['groups'] = cls._holiday_groups_for_import()
        return preview

    @classmethod
    def _build_holiday_import_preview(cls, file_obj):
        rows = StudentViewSet._read_xlsx_rows(file_obj)
        if not rows:
            raise ValidationError({'file': 'Файл пустой.'})
        aliases = {
            'title': {'название', 'праздник', 'title', 'holiday', 'name'},
            'date': {'дата', 'date', 'day'},
        }
        header = [StudentViewSet._normalize_header(v) for v in rows[0]]
        columns = {}
        for key, names in aliases.items():
            for idx, name in enumerate(header):
                if name in names:
                    columns[key] = idx
                    break
        missing = [label for key, label in [('title', 'Название'), ('date', 'Дата')] if key not in columns]
        if missing:
            raise ValidationError({'file': f'Нет обязательных колонок: {", ".join(missing)}.'})

        preview_rows = []
        for row_index, row in enumerate(rows[1:], start=2):
            def get(key):
                idx = columns.get(key)
                return str(row[idx] if idx is not None and idx < len(row) else '').strip()

            title = get('title') or 'Праздничный день'
            parsed_date = cls._parse_import_date(get('date'))
            errors = []
            warnings = []
            if not parsed_date:
                errors.append('Дата обязательна в формате ДД.ММ.ГГГГ.')
            elif Holiday.objects.filter(date=parsed_date, group__isnull=True).exists():
                warnings.append('На эту дату уже есть праздник для всех групп.')

            preview_rows.append({
                'row_number': row_index,
                'title': title,
                'date': parsed_date.isoformat() if parsed_date else '',
                'mode': 'all',
                'groups': [],
                'errors': errors,
                'warnings': warnings,
                'valid': not errors,
            })

        return cls._holiday_import_summary({
            'rows': preview_rows,
            'format': {
                'required_columns': ['Название', 'Дата'],
                'date_format': 'ДД.ММ.ГГГГ',
            },
        })

    @classmethod
    def _holiday_preview_from_submitted_rows(cls, raw_rows):
        if not isinstance(raw_rows, list):
            raise ValidationError({'rows': 'Передайте строки предпросмотра списком.'})
        group_ids = {g.id for g in Group.objects.all()}
        preview_rows = []
        for index, raw in enumerate(raw_rows, start=1):
            if not isinstance(raw, dict):
                continue
            row_date = cls._parse_import_date(raw.get('date'))
            mode = str(raw.get('mode') or 'all').strip().lower()
            if mode not in {'all', 'selected', 'skip'}:
                mode = 'all'
            selected_groups = []
            for group_id in raw.get('groups') or []:
                try:
                    group_id = int(group_id)
                except (TypeError, ValueError):
                    continue
                if group_id in group_ids and group_id not in selected_groups:
                    selected_groups.append(group_id)
            errors = []
            if not row_date:
                errors.append('Дата обязательна в формате ДД.ММ.ГГГГ.')
            if mode == 'selected' and not selected_groups:
                errors.append('Выберите хотя бы одну группу или режим "Все группы".')
            preview_rows.append({
                'row_number': raw.get('row_number') or index + 1,
                'title': str(raw.get('title') or 'Праздничный день').strip(),
                'date': row_date.isoformat() if row_date else '',
                'mode': mode,
                'groups': selected_groups,
                'errors': errors,
                'warnings': [str(w) for w in (raw.get('warnings') or []) if str(w)],
                'valid': not errors,
            })
        return cls._holiday_import_summary({'rows': preview_rows})

    @action(detail=False, methods=['post'], url_path='import-excel')
    def import_excel(self, request):
        if not is_staff_role(request.user):
            raise PermissionDenied('Только менеджер, методист или админ может импортировать праздники.')
        file_obj = request.FILES.get('file')
        if not file_obj:
            raise ValidationError({'file': 'Выберите Excel-файл.'})
        mode = str(request.data.get('mode') or 'preview').strip().lower()
        preview = self._build_holiday_import_preview(file_obj)
        if mode == 'preview':
            return Response(preview)
        if mode != 'import':
            raise ValidationError({'mode': 'Доступны режимы preview или import.'})
        submitted_rows = request.data.get('rows_json')
        if submitted_rows:
            try:
                submitted_rows = json.loads(submitted_rows)
            except json.JSONDecodeError:
                raise ValidationError({'rows_json': 'Не удалось прочитать строки предпросмотра.'})
            preview = self._holiday_preview_from_submitted_rows(submitted_rows)

        created_count = 0
        updated_count = 0
        with transaction.atomic():
            for row in preview['rows']:
                if not row.get('valid') or row.get('mode') == 'skip':
                    continue
                target_date = self._parse_import_date(row.get('date'))
                title = row.get('title') or 'Праздничный день'
                target_group_ids = [None] if row.get('mode') == 'all' else row.get('groups', [])
                for group_id in target_group_ids:
                    holiday, created = Holiday.objects.update_or_create(
                        date=target_date,
                        group_id=group_id,
                        defaults={'title': title},
                    )
                    if created:
                        created_count += 1
                        self._shift_lessons(holiday)
                    else:
                        updated_count += 1

        preview['created_count'] = created_count
        preview['updated_count'] = updated_count
        return Response(preview, status=status.HTTP_201_CREATED)

    def _shift_lessons(self, holiday):
        day_slots = ScheduleSlot.objects.filter(lesson_date=holiday.date)
        if holiday.group_id:
            day_slots = day_slots.filter(group_id=holiday.group_id)

        for slot in day_slots:
            target_date = slot.lesson_date + timedelta(days=7)
            for _ in range(52):
                clash_holiday = Holiday.objects.filter(date=target_date).filter(group_id=slot.group_id).exists()
                clash_global = Holiday.objects.filter(date=target_date, group__isnull=True).exists()
                clash_slot = ScheduleSlot.objects.filter(
                    group_id=slot.group_id,
                    lesson_date=target_date,
                    start_time=slot.start_time,
                ).exclude(id=slot.id).exists()
                if not (clash_holiday or clash_global or clash_slot):
                    break
                target_date = target_date + timedelta(days=7)
            slot.moved_from_date = slot.lesson_date
            slot.lesson_date = target_date
            slot.weekday = target_date.weekday()
            slot.save(update_fields=['lesson_date', 'weekday', 'moved_from_date'])


class SubjectViewSet(viewsets.ModelViewSet):
    queryset = Subject.objects.all()
    serializer_class = SubjectSerializer
    permission_classes = [StaffWriteOrAuthRead]

    def _role(self):
        profile = getattr(self.request.user, 'profile', None)
        return getattr(profile, 'role', '') if profile else ''

    def _can_manage(self):
        role = self._role()
        return self.request.user.is_staff or role in ('admin', 'methodist', 'manager')

    def perform_create(self, serializer):
        if not self._can_manage():
            raise PermissionDenied('Только методист, менеджер или админ может создавать предметы.')
        serializer.save()

    def perform_update(self, serializer):
        if not self._can_manage():
            raise PermissionDenied('Только методист, менеджер или админ может редактировать предметы.')
        serializer.save()

    def perform_destroy(self, instance):
        if not self._can_manage():
            raise PermissionDenied('Только методист, менеджер или админ может удалять предметы.')
        instance.delete()


class LessonTopicViewSet(viewsets.ModelViewSet):
    queryset = LessonTopic.objects.select_related('subject', 'method_package')
    serializer_class = LessonTopicSerializer
    permission_classes = [StaffWriteOrAuthRead]


class ChatRoomViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ChatRoom.objects.select_related('group', 'direct_user_a', 'direct_user_b')
    serializer_class = ChatRoomSerializer

    def get_queryset(self):
        role = _role_for_user(self.request.user)
        allowed_room_types = _allowed_room_types_for_role(role)
        if not allowed_room_types:
            return ChatRoom.objects.none()
        group_ids = _accessible_group_ids(self.request.user, role)
        _ensure_chat_rooms_for_groups(group_ids)
        return (
            super()
            .get_queryset()
            .filter(
                Q(group_id__in=group_ids, room_type__in=allowed_room_types)
                | Q(group_id__in=group_ids, room_type='direct', direct_user_a=self.request.user)
                | Q(group_id__in=group_ids, room_type='direct', direct_user_b=self.request.user)
            )
            .order_by('group__name', 'room_type')
        )

    @staticmethod
    def _latest_message(room):
        prefetched = getattr(room, 'prefetched_latest_messages', None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return room.messages.order_by('-id').first()

    def _read_state_map(self, rooms):
        return {
            item.room_id: item.last_read_message_id or 0
            for item in ChatReadState.objects.filter(user=self.request.user, room__in=rooms)
        }

    @action(detail=False, methods=['get'])
    def unread(self, request):
        rooms = list(
            self.get_queryset().prefetch_related(
                models.Prefetch(
                    'messages',
                    queryset=Message.objects.order_by('-id'),
                    to_attr='prefetched_latest_messages',
                )
            )
        )
        read_map = self._read_state_map(rooms)
        data = []
        for room in rooms:
            latest = self._latest_message(room)
            latest_id = latest.id if latest else 0
            unread = bool(
                latest
                and latest_id > read_map.get(room.id, 0)
                and latest.sender_id != request.user.id
            )
            data.append({
                'room': room.id,
                'latest_message': latest_id,
                'last_read_message': read_map.get(room.id, 0),
                'unread': unread,
            })
        return Response(data)

    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        room = self.get_object()
        role = _role_for_user(request.user)
        if not _can_access_room(request.user, role, room):
            raise PermissionDenied('Нет доступа к этому чату.')
        latest = room.messages.order_by('-id').first()
        state_obj, _ = ChatReadState.objects.get_or_create(user=request.user, room=room)
        if latest and (
            not state_obj.last_read_message_id
            or latest.id > state_obj.last_read_message_id
        ):
            state_obj.last_read_message = latest
            state_obj.save(update_fields=['last_read_message', 'updated_at'])
        return Response({
            'room': room.id,
            'last_read_message': state_obj.last_read_message_id or 0,
        })

    @action(detail=False, methods=['get'])
    def participants(self, request):
        role = _role_for_user(request.user)
        if role not in {'teacher', 'manager', 'admin', 'methodist'}:
            raise PermissionDenied('Нет доступа к списку участников.')
        group_id = request.query_params.get('group')
        if not group_id:
            raise ValidationError({'group': 'Нужно передать группу.'})
        group = get_object_or_404(Group.objects.prefetch_related('students__parents', 'teachers'), pk=group_id)
        if group.id not in _accessible_group_ids(request.user, role):
            raise PermissionDenied('Нет доступа к этой группе.')
        q = str(request.query_params.get('q') or '').strip().lower()
        participants = [p for p in _chat_participants_for_group(group) if p['user_id'] != request.user.id]
        if q:
            participants = [
                p for p in participants
                if p['name'].lower().startswith(q) or p['subtitle'].lower().startswith(q)
            ]
        participants.sort(key=lambda p: (p['role'], p['name']))
        return Response(participants)

    @action(detail=False, methods=['post'])
    def direct(self, request):
        role = _role_for_user(request.user)
        if role not in {'teacher', 'manager', 'admin', 'methodist'}:
            raise PermissionDenied('Нет доступа к личным чатам.')
        target_user_id = int(request.data.get('user_id') or 0)
        group_id = int(request.data.get('group') or 0)
        if not target_user_id or not group_id:
            raise ValidationError({'detail': 'Нужно передать user_id и group.'})
        group = get_object_or_404(Group.objects.prefetch_related('students__parents', 'teachers'), pk=group_id)
        if group.id not in _accessible_group_ids(request.user, role):
            raise PermissionDenied('Нет доступа к этой группе.')
        allowed_targets = {p['user_id'] for p in _chat_participants_for_group(group)}
        if target_user_id == request.user.id or target_user_id not in allowed_targets:
            raise PermissionDenied('Нельзя открыть чат с этим пользователем.')
        user_a_id, user_b_id = sorted([request.user.id, target_user_id])
        room, _ = ChatRoom.objects.get_or_create(
            group=group,
            room_type='direct',
            direct_user_a_id=user_a_id,
            direct_user_b_id=user_b_id,
        )
        return Response(ChatRoomSerializer(room, context={'request': request}).data)

    @action(detail=True, methods=['get', 'post'])
    def messages(self, request, pk=None):
        room = self.get_object()
        role = _role_for_user(request.user)
        if not _can_access_room(request.user, role, room):
            raise PermissionDenied('Нет доступа к этому чату.')

        if request.method.lower() == 'post':
            text = str(request.data.get('text', '')).strip()
            attachment = request.FILES.get('attachment')
            if not text and not attachment:
                raise ValidationError({'detail': 'Нужно передать текст сообщения или файл.'})
            sender_type, sender_name = _sender_meta(request.user, role)
            message = Message.objects.create(
                group=room.group,
                room=room,
                sender=request.user,
                sender_type=sender_type,
                sender_name=sender_name,
                text=text,
                attachment=attachment,
                attachment_name=attachment.name if attachment else '',
            )
            return Response(MessageSerializer(message, context={'request': request}).data, status=status.HTTP_201_CREATED)

        messages_qs = room.messages.order_by('-created_at')[:100]
        return Response(MessageSerializer(messages_qs, many=True, context={'request': request}).data)


class MessageViewSet(viewsets.ModelViewSet):
    queryset = Message.objects.select_related('group', 'room', 'room__direct_user_a', 'room__direct_user_b')
    serializer_class = MessageSerializer

    def get_queryset(self):
        role = _role_for_user(self.request.user)
        group_ids = _accessible_group_ids(self.request.user, role)
        allowed_room_types = _allowed_room_types_for_role(role)
        if not group_ids or not allowed_room_types:
            return Message.objects.none()
        qs = (
            super()
            .get_queryset()
            .filter(
                Q(group_id__in=group_ids, room__room_type__in=allowed_room_types)
                | Q(group_id__in=group_ids, room__room_type='direct', room__direct_user_a=self.request.user)
                | Q(group_id__in=group_ids, room__room_type='direct', room__direct_user_b=self.request.user)
            )
            .order_by('-created_at')
        )
        room_id = self.request.query_params.get('room')
        if room_id:
            qs = qs.filter(room_id=room_id)
        return qs

    def destroy(self, request, *args, **kwargs):
        message = self.get_object()
        role = _role_for_user(request.user)
        owns_message = _message_owned_by_user(message, request.user, role)
        can_moderate = request.user.is_staff or role in ('admin', 'manager')
        if not (owns_message or can_moderate):
            raise PermissionDenied('Можно удалять только свои сообщения.')
        attachment = message.attachment
        attachment_name = attachment.name if attachment else ''
        message.delete()
        if attachment_name:
            try:
                attachment.storage.delete(attachment_name)
            except Exception:
                pass
        return Response(status=status.HTTP_204_NO_CONTENT)


class EventViewSet(viewsets.ModelViewSet):
    queryset = Event.objects.select_related('group')
    serializer_class = EventSerializer
    permission_classes = [SocialContentPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        role = _role_for_user(user)
        if not (is_staff_role(user) or role == 'teacher'):
            accessible = _accessible_group_ids(user, role)
            qs = qs.filter(Q(group_id__in=accessible) | Q(group__isnull=True))
        group_id = str(self.request.query_params.get('group') or '').strip()
        if group_id and group_id != 'all':
            qs = qs.filter(Q(group_id=group_id) | Q(group__isnull=True))
        return qs


class FeedPostViewSet(viewsets.ModelViewSet):
    queryset = FeedPost.objects.select_related('group')
    serializer_class = FeedPostSerializer
    permission_classes = [SocialContentPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        role = _role_for_user(user)
        if not (is_staff_role(user) or role == 'teacher'):
            accessible = _accessible_group_ids(user, role)
            qs = qs.filter(Q(group_id__in=accessible) | Q(group__isnull=True))
        group_id = str(self.request.query_params.get('group') or '').strip()
        if group_id and group_id != 'all':
            qs = qs.filter(Q(group_id=group_id) | Q(group__isnull=True))
        return qs


class SocialGroupsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = _role_for_user(request.user)
        qs = Group.objects.order_by('name', 'id')
        if not (is_staff_role(request.user) or role == 'teacher'):
            qs = qs.filter(id__in=_accessible_group_ids(request.user, role))
        return Response([{'id': 'all', 'name': 'Все группы'}, *list(qs.values('id', 'name'))])


class MethodAssignmentViewSet(viewsets.ModelViewSet):
    queryset = MethodAssignment.objects.select_related('method_package', 'teacher', 'teacher__user', 'granted_by')
    serializer_class = MethodAssignmentSerializer

    def _role(self):
        profile = getattr(self.request.user, 'profile', None)
        return getattr(profile, 'role', '') if profile else ''

    def _display_name(self):
        user = self.request.user
        role = self._role()
        if user.is_staff and role in ('', 'admin'):
            return user.get_username() or 'Админ'
        if role == 'teacher':
            t = getattr(user, 'teacher_profile', None)
            if t:
                return f"{t.last_name} {t.first_name}".strip()
        if role == 'methodist':
            return user.get_username() or 'Методист'
        return user.get_username() or 'Пользователь'

    def _subject_id_for_assignment(self, assignment: MethodAssignment):
        return getattr(assignment.method_package, 'subject_id', None)

    def _ordered_subject_assignments(self, teacher: Teacher, subject_id: int):
        if not subject_id:
            return MethodAssignment.objects.none()
        return (
            MethodAssignment.objects
            .filter(teacher=teacher, method_package__subject_id=subject_id)
            .select_related('method_package')
            .order_by('method_package__method_number', 'id')
        )

    def _enforce_sequential_access(self, teacher: Teacher, subject_id: int):
        """
        Для предмета у преподавателя в разработке может быть доступен только один следующий метод:
        - done/review => can_edit=False
        - первый из todo/in_progress => can_edit=True
        - остальные todo/in_progress => can_edit=False
        """
        qs = list(self._ordered_subject_assignments(teacher, subject_id))
        next_open_given = False
        for item in qs:
            if item.status == 'done':
                desired = False
            elif item.status == 'review':
                desired = False
                next_open_given = True
            elif item.status in ('todo', 'in_progress'):
                if not next_open_given:
                    desired = True
                    next_open_given = True
                else:
                    desired = False
            else:
                desired = item.can_edit
            if item.can_edit != desired:
                item.can_edit = desired
                item.save(update_fields=['can_edit'])

    def get_queryset(self):
        qs = super().get_queryset()
        role = self._role()
        if self.request.user.is_staff or role in ('admin', 'methodist'):
            return qs
        if role == 'teacher':
            teacher = getattr(self.request.user, 'teacher_profile', None)
            teacher_qs = qs.filter(teacher__user=self.request.user)
            # Safety net: keep sequential lock consistent even for legacy/edited data.
            if teacher:
                subject_ids = {
                    int(sid) for sid in teacher_qs
                    .values_list('method_package__subject_id', flat=True)
                    if sid
                }
                for subject_id in subject_ids:
                    self._enforce_sequential_access(teacher, subject_id)
                teacher_qs = qs.filter(teacher__user=self.request.user)
            return teacher_qs
        return qs.none()

    def perform_create(self, serializer):
        role = self._role()
        if not (self.request.user.is_staff or role in ('admin', 'methodist')):
            raise PermissionDenied('Только методист или админ может назначать методпакеты.')
        assignment = serializer.save(granted_by=self.request.user)
        subject_id = self._subject_id_for_assignment(assignment)
        if subject_id:
            self._enforce_sequential_access(assignment.teacher, subject_id)

    def perform_update(self, serializer):
        role = self._role()
        if self.request.user.is_staff or role in ('admin', 'methodist'):
            assignment = serializer.save()
            subject_id = self._subject_id_for_assignment(assignment)
            if subject_id:
                self._enforce_sequential_access(assignment.teacher, subject_id)
            return
        if role == 'teacher':
            instance = self.get_object()
            if instance.teacher.user_id != self.request.user.id:
                raise PermissionDenied('Можно изменять только свои назначения.')
            allowed = {'status', 'notes'}
            incoming = set(serializer.validated_data.keys())
            if not incoming.issubset(allowed):
                raise PermissionDenied('Преподаватель может менять только статус и заметки.')
            if not instance.can_edit and ('status' in incoming or 'notes' in incoming):
                raise PermissionDenied('Этот метод пока недоступен для разработки. Сначала завершите предыдущий.')
            serializer.save()
            return
        raise PermissionDenied('Нет прав.')

    def perform_destroy(self, instance):
        role = self._role()
        if not (self.request.user.is_staff or role in ('admin', 'methodist')):
            raise PermissionDenied('Только методист или админ может удалять назначения.')
        teacher = instance.teacher
        subject_id = self._subject_id_for_assignment(instance)
        instance.delete()
        if subject_id:
            self._enforce_sequential_access(teacher, subject_id)

    @action(detail=False, methods=['post'])
    def bulk_assign_subject(self, request):
        role = self._role()
        if not (self.request.user.is_staff or role in ('admin', 'methodist')):
            raise PermissionDenied('Только методист или админ может назначать методпакеты.')

        teacher_id = request.data.get('teacher')
        subject_id = request.data.get('subject')
        if not teacher_id:
            raise ValidationError({'teacher': 'Нужно выбрать преподавателя.'})
        if not subject_id:
            raise ValidationError({'subject': 'Нужно выбрать предмет.'})

        try:
            teacher = Teacher.objects.get(id=int(teacher_id))
        except (Teacher.DoesNotExist, TypeError, ValueError):
            raise ValidationError({'teacher': 'Преподаватель не найден.'})
        try:
            subject = Subject.objects.get(id=int(subject_id))
        except (Subject.DoesNotExist, TypeError, ValueError):
            raise ValidationError({'subject': 'Предмет не найден.'})

        status_value = str(request.data.get('status') or 'todo')
        if status_value not in dict(MethodAssignment.STATUS_CHOICES):
            raise ValidationError({'status': 'Недопустимый статус.'})
        try:
            start_method_number = int(request.data.get('start_method_number') or 1)
        except (TypeError, ValueError):
            raise ValidationError({'start_method_number': 'Номер урока должен быть числом от 1 до 12.'})
        if start_method_number < 1 or start_method_number > 12:
            raise ValidationError({'start_method_number': 'Номер урока должен быть от 1 до 12.'})
        deadline_value = request.data.get('deadline') or None
        notes_value = str(request.data.get('notes') or '').strip()

        methods = list(MethodPackage.objects.filter(subject=subject).order_by('method_number', 'id'))
        by_number = {int(m.method_number): m for m in methods}
        placeholder_methods_created = []
        for n in range(1, 13):
            if n in by_number:
                continue
            method_obj, created_flag = MethodPackage.objects.get_or_create(
                subject=subject,
                method_number=n,
                defaults={
                    'title': f'Урок {n}',
                    'description': '',
                    'content_blocks': [],
                },
            )
            by_number[n] = method_obj
            if created_flag:
                placeholder_methods_created.append(n)
        missing_numbers = [n for n in range(1, 13) if n not in by_number]

        existing_assignments = {
            int(mid) for mid in MethodAssignment.objects.filter(
                teacher=teacher,
                method_package_id__in=[m.id for m in by_number.values()],
            ).values_list('method_package_id', flat=True)
        }

        created = []
        skipped_existing = []
        for n in range(start_method_number, 13):
            method_obj = by_number.get(n)
            if not method_obj:
                continue
            if method_obj.id in existing_assignments:
                skipped_existing.append(n)
                continue
            assignment = MethodAssignment.objects.create(
                method_package=method_obj,
                teacher=teacher,
                granted_by=request.user,
                deadline=deadline_value,
                can_edit=False,
                status=status_value,
                notes=notes_value,
            )
            created.append(assignment)
            if notes_value:
                self._add_comment(assignment, notes_value)

        self._enforce_sequential_access(teacher, subject.id)

        return Response({
            'teacher': teacher.id,
            'teacher_name': f"{teacher.last_name} {teacher.first_name}".strip(),
            'subject': subject.id,
            'subject_name': subject.name,
            'start_method_number': start_method_number,
            'created_count': len(created),
            'existing_methods_skipped': skipped_existing,
            'missing_method_numbers': missing_numbers,
            'placeholder_methods_created': placeholder_methods_created,
            'created': MethodAssignmentSerializer(created, many=True).data,
        })

    def _can_access_assignment(self, instance):
        role = self._role()
        if self.request.user.is_staff or role in ('admin', 'methodist'):
            return True
        return role == 'teacher' and instance.teacher.user_id == self.request.user.id

    def _add_comment(self, assignment, text: str, attachment=None):
        text = str(text or '').strip()
        if not text and not attachment:
            return None
        role = self._role()
        sender_role = 'admin' if (self.request.user.is_staff and role in ('', 'admin')) else (role or 'user')
        return MethodAssignmentComment.objects.create(
            assignment=assignment,
            sender=self.request.user,
            sender_role=sender_role,
            sender_name=self._display_name(),
            text=text,
            attachment=attachment,
            attachment_name=attachment.name if attachment else '',
        )

    @action(detail=True, methods=['get', 'post'])
    def comments(self, request, pk=None):
        assignment = self.get_object()
        if not self._can_access_assignment(assignment):
            raise PermissionDenied('Нет доступа к комментариям этого назначения.')
        if request.method.lower() == 'post':
            text = str(request.data.get('text', '')).strip()
            attachment = request.FILES.get('attachment')
            if not text and not attachment:
                raise ValidationError({'text': 'Комментарий или файл обязательны.'})
            comment = self._add_comment(assignment, text, attachment=attachment)
            return Response(MethodAssignmentCommentSerializer(comment, context={'request': request}).data, status=status.HTTP_201_CREATED)
        qs = assignment.comments.select_related('sender').order_by('-created_at')[:200]
        return Response(MethodAssignmentCommentSerializer(qs, many=True, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        assignment = self.get_object()
        role = self._role()
        if not (role == 'teacher' and assignment.teacher.user_id == self.request.user.id):
            raise PermissionDenied('Только назначенный преподаватель может отправить метод на проверку.')
        if not assignment.can_edit:
            raise PermissionDenied('Этот метод пока недоступен для сдачи. Сначала завершите предыдущий.')
        assignment.status = 'review'
        assignment.can_edit = False
        assignment.save(update_fields=['status', 'can_edit'])
        self._add_comment(assignment, request.data.get('comment') or request.data.get('text') or 'Отправлено на проверку.')
        subject_id = self._subject_id_for_assignment(assignment)
        if subject_id:
            self._enforce_sequential_access(assignment.teacher, subject_id)
        return Response(MethodAssignmentSerializer(assignment).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        role = self._role()
        if not (self.request.user.is_staff or role in ('admin', 'methodist')):
            raise PermissionDenied('Только методист или админ может подтверждать метод.')
        assignment = self.get_object()
        assignment.status = 'done'
        assignment.can_edit = False
        assignment.save(update_fields=['status', 'can_edit'])
        self._add_comment(assignment, request.data.get('comment') or request.data.get('text') or 'Методпакет подтвержден и опубликован.')
        subject_id = self._subject_id_for_assignment(assignment)
        if subject_id:
            self._enforce_sequential_access(assignment.teacher, subject_id)
        return Response(MethodAssignmentSerializer(assignment).data)

    @action(detail=True, methods=['post'])
    def rework(self, request, pk=None):
        role = self._role()
        if not (self.request.user.is_staff or role in ('admin', 'methodist')):
            raise PermissionDenied('Только методист или админ может отправить на доработку.')
        assignment = self.get_object()
        comment_text = str(request.data.get('comment') or request.data.get('text') or '').strip()
        if not comment_text:
            raise ValidationError({'comment': 'Укажите комментарий для доработки.'})
        assignment.status = 'in_progress'
        assignment.can_edit = True
        assignment.notes = comment_text
        assignment.save(update_fields=['status', 'can_edit', 'notes'])
        self._add_comment(
            assignment,
            f'Отправлено на доработку.\nКомментарий методиста: {comment_text}'
        )
        subject_id = self._subject_id_for_assignment(assignment)
        if subject_id:
            self._enforce_sequential_access(assignment.teacher, subject_id)
        return Response(MethodAssignmentSerializer(assignment).data)


class UserProfileViewSet(viewsets.ModelViewSet):
    queryset = UserProfile.objects.select_related('user')
    serializer_class = UserProfileSerializer
    permission_classes = [IsMethodistOrAdmin]

    def _actor_role(self):
        profile = getattr(self.request.user, 'profile', None)
        return getattr(profile, 'role', '') if profile else ''

    def _can_manage_profiles(self):
        role = self._actor_role()
        return self.request.user.is_staff or role in ('admin', 'methodist')

    def _target_role_from_request(self, instance=None):
        target_role = str(self.request.data.get('role') or '').strip().lower()
        if not target_role and instance is not None:
            target_role = str(instance.role or '').strip().lower()
        if not AppRole.objects.filter(key=target_role).exists():
            raise ValidationError({'role': 'Такой роли нет в справочнике ролей.'})
        return target_role

    def get_queryset(self):
        if not self._can_manage_profiles():
            return UserProfile.objects.none()
        qs = super().get_queryset()
        role_filter = self.request.query_params.get('role')
        if role_filter:
            qs = qs.filter(role=role_filter)
        return qs

    def perform_create(self, serializer):
        if not self._can_manage_profiles():
            raise PermissionDenied('Недостаточно прав.')
        serializer.save(role=self._target_role_from_request())

    def perform_update(self, serializer):
        if not self._can_manage_profiles():
            raise PermissionDenied('Недостаточно прав.')
        instance = self.get_object()
        serializer.save(role=self._target_role_from_request(instance))

    def perform_destroy(self, instance):
        if not self._can_manage_profiles():
            raise PermissionDenied('Недостаточно прав.')
        user = instance.user
        instance.delete()
        if user:
            user.delete()


class AppRoleViewSet(viewsets.ModelViewSet):
    queryset = AppRole.objects.all()
    serializer_class = AppRoleSerializer
    permission_classes = [IsMethodistOrAdmin]

    def perform_destroy(self, instance):
        if instance.is_system:
            raise PermissionDenied('Системную роль нельзя удалить.')
        if UserProfile.objects.filter(role=instance.key).exists():
            raise ValidationError({'role': 'Нельзя удалить роль, пока она назначена пользователям.'})
        instance.delete()


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .crypto import transport_key_b64
        profile = getattr(request.user, 'profile', None)
        if profile is None:
            data = {
                'username': request.user.username,
                'email': request.user.email,
                'role': 'admin' if request.user.is_staff else 'unknown',
                'is_staff': request.user.is_staff,
            }
        else:
            data = UserProfileSerializer(profile).data
        # Транспортный ключ для расшифровки сообщений на фронте через Web Crypto API.
        # Выдаётся ТОЛЬКО аутентифицированному пользователю.
        data['transport_key'] = transport_key_b64()
        return Response(data)


class MediaUploadView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({'detail': 'Файл не передан'}, status=status.HTTP_400_BAD_REQUEST)
        path = default_storage.save(f'uploads/{file_obj.name}', file_obj)
        return Response({'url': default_storage.url(path), 'path': path})


class MessageAttachmentView(APIView):
    """
    Выдаёт расшифрованное вложение сообщения только участнику соответствующего room-а.
    Прямой доступ к /media/chat_attachments/ закрыт — этот эндпоинт единственный путь.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        message = get_object_or_404(Message.objects.select_related('room', 'group'), pk=pk)
        if not message.attachment:
            return Response({'detail': 'У этого сообщения нет вложения.'}, status=status.HTTP_404_NOT_FOUND)

        role = _role_for_user(request.user)
        if message.room is not None:
            if not _can_access_room(request.user, role, message.room):
                raise PermissionDenied('Нет доступа к этому файлу.')
        else:
            if message.group_id not in _accessible_group_ids(request.user, role):
                raise PermissionDenied('Нет доступа к этому файлу.')

        storage = message.attachment.storage
        try:
            data = storage.read_decrypted(message.attachment.name)
        except Exception:
            return Response({'detail': 'Не удалось расшифровать файл.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        filename = message.attachment_name or message.attachment.name.rsplit('/', 1)[-1]
        response = HttpResponse(data, content_type='application/octet-stream')
        response['Content-Disposition'] = f"attachment; filename*=UTF-8''{urlquote(filename)}"
        response['Content-Length'] = str(len(data))
        return response


class MethodAssignmentCommentAttachmentView(APIView):
    """
    Выдаёт вложение из диалога по методпакету только методисту/админу
    или назначенному преподавателю.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        comment = get_object_or_404(
            MethodAssignmentComment.objects.select_related('assignment', 'assignment__teacher'),
            pk=pk,
        )
        if not comment.attachment:
            return Response({'detail': 'У комментария нет вложения.'}, status=status.HTTP_404_NOT_FOUND)

        role = _role_for_user(request.user)
        allowed = (
            request.user.is_staff
            or role in ('admin', 'methodist', 'manager')
            or (role == 'teacher' and comment.assignment.teacher.user_id == request.user.id)
        )
        if not allowed:
            raise PermissionDenied('Нет доступа к этому файлу.')

        storage = comment.attachment.storage
        try:
            data = storage.read_decrypted(comment.attachment.name)
        except Exception:
            return Response({'detail': 'Не удалось расшифровать файл.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        filename = comment.attachment_name or comment.attachment.name.rsplit('/', 1)[-1]
        response = HttpResponse(data, content_type='application/octet-stream')
        response['Content-Disposition'] = f"attachment; filename*=UTF-8''{urlquote(filename)}"
        response['Content-Length'] = str(len(data))
        return response


class MethodAssignmentCommentView(APIView):
    """Удаление сообщения из диалога по методпакету участником этого диалога."""
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        comment = get_object_or_404(
            MethodAssignmentComment.objects.select_related('assignment', 'assignment__teacher'),
            pk=pk,
        )
        role = _role_for_user(request.user)
        owns_comment = comment.sender_id == request.user.id
        allowed = (
            request.user.is_staff
            or role in ('admin', 'manager')
            or owns_comment
        )
        if not allowed:
            raise PermissionDenied('Нет доступа к этому сообщению.')

        attachment = comment.attachment
        attachment_name = attachment.name if attachment else ''
        comment.delete()
        if attachment_name:
            try:
                attachment.storage.delete(attachment_name)
            except Exception:
                pass
        return Response(status=status.HTTP_204_NO_CONTENT)


@ensure_csrf_cookie
def login_page(request):
    return render(request, 'login.html')


@ensure_csrf_cookie
def admin_console(request):
    return render(request, 'console.html', {
        'console_title': 'Консоль управления',
        'console_root': '/console/',
        'console_create_root': '/console/create/',
    })


@ensure_csrf_cookie
def admin_create_page(request, model):
    allowed = {'groups', 'parents', 'students', 'teachers', 'methodists', 'managers', 'roles', 'profiles', 'subjects', 'lessons', 'methods', 'assignments', 'schedule', 'holidays', 'events', 'feed'}
    if model not in allowed:
        model = 'groups'
    return render(request, 'console_create.html', {
        'model': model,
        'console_root': '/console/',
        'console_create_root': '/console/create/',
    })


@ensure_csrf_cookie
def student_page(request):
    return render(request, 'student.html')


@ensure_csrf_cookie
def parent_page(request):
    return render(request, 'role_portal.html', {
        'portal_role': 'parent',
        'portal_title': 'Классы ребенка',
    })


@ensure_csrf_cookie
def teacher_page(request):
    return render(request, 'role_portal.html', {
        'portal_role': 'teacher',
        'portal_title': 'Мои классы',
    })


@ensure_csrf_cookie
def methodist_page(request):
    return render(request, 'methodist_portal.html', {
        'portal_title': 'Кабинет методиста',
    })


@ensure_csrf_cookie
def manager_page(request):
    return render(request, 'role_portal.html', {
        'portal_role': 'manager',
        'portal_title': 'Кабинет менеджера учебного процесса',
    })


@ensure_csrf_cookie
def manager_console_page(request):
    return render(request, 'console.html', {
        'console_title': 'Управление учебным процессом',
        'console_root': '/manager/console/',
        'console_create_root': '/manager/create/',
    })


@ensure_csrf_cookie
def manager_create_page(request, model):
    allowed = {'groups', 'parents', 'students', 'teachers', 'schedule', 'holidays', 'events', 'feed'}
    if model not in allowed:
        model = 'groups'
    return render(request, 'console_create.html', {
        'model': model,
        'console_root': '/manager/console/',
        'console_create_root': '/manager/create/',
    })


@csrf_exempt
@require_POST
def session_login(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}

    username = str(payload.get('username', '')).strip()
    password = str(payload.get('password', ''))
    if not username or not password:
        return JsonResponse({'detail': 'Логин и пароль обязательны.'}, status=400)

    user = authenticate(request, username=username, password=password)
    if not user:
        return JsonResponse({'detail': 'Неверный логин или пароль.'}, status=401)

    login(request, user)
    profile = getattr(user, 'profile', None)
    role = getattr(profile, 'role', 'admin' if user.is_staff else 'unknown')
    return JsonResponse({
        'ok': True,
        'username': user.username,
        'role': role,
        'is_staff': user.is_staff,
    })


@csrf_exempt
@require_POST
def session_logout(request):
    logout(request)
    return JsonResponse({'ok': True})
