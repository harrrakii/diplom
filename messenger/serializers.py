from rest_framework import serializers
import re
from django.contrib.auth import get_user_model

from .crypto import transport_encrypt_str
from .models import AppRole, Group, Teacher, Parent, Student, MethodPackage, ScheduleSlot, ChatRoom, Message, Event, FeedPost, MethodAssignment, MethodAssignmentComment, UserProfile, Holiday, Subject, LessonTopic
User = get_user_model()


def _normalize_phone(phone: str) -> str:
    if not phone:
        return ''
    digits = re.sub(r'\D', '', phone)
    if digits.startswith('8'):
        digits = digits[1:]
    elif digits.startswith('7'):
        digits = digits[1:]
    if len(digits) != 10 or not digits.isdigit():
        raise serializers.ValidationError('Неверный формат телефона')
    return f'+7 ({digits[:3]}) {digits[3:6]}-{digits[6:8]}-{digits[8:10]}'


def _normalize_email(email: str) -> str:
    return email.lower() if email else ''


# --- Контроль доступа к PII в API ответах -----------------------------------
# Шифрование защищает БД от offline-утечки, эти проверки — от того,
# что обычный авторизованный юзер увидит чужие email/phone/initial_password.
PII_VISIBLE_ROLES = {'admin', 'methodist', 'manager'}


def _user_role(user):
    if not user or not user.is_authenticated:
        return ''
    profile = getattr(user, 'profile', None)
    return getattr(profile, 'role', '') if profile else ('admin' if user.is_staff else '')


def _can_see_pii(user):
    """admin/methodist/manager + staff. Остальные не видят чужие email/phone."""
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    return _user_role(user) in PII_VISIBLE_ROLES


def _can_see_initial_password(user):
    """Администратор и менеджер видят стартовые пароли только в разрешённом контексте."""
    if not user or not user.is_authenticated:
        return False
    return user.is_staff or _user_role(user) in {'admin', 'manager'}


def _is_self(user, obj):
    """Учитель/родитель/студент может видеть свои собственные PII."""
    return bool(user and user.is_authenticated and getattr(obj, 'user_id', None) == user.id)


def _is_create_response(serializer):
    """Сериализатор отдаёт ответ на POST (т.е. только что созданная запись)."""
    view = serializer.context.get('view')
    return getattr(view, 'action', None) == 'create'


class SubjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = Subject
        fields = ['id', 'name']


class MethodPackageSerializer(serializers.ModelSerializer):
    subject_name = serializers.CharField(source='subject.name', read_only=True)

    def validate(self, attrs):
        subject = attrs.get('subject', getattr(self.instance, 'subject', None))
        method_number = attrs.get('method_number', getattr(self.instance, 'method_number', None))
        if not subject:
            raise serializers.ValidationError({'subject': 'Нужно выбрать предмет.'})
        if not method_number or method_number < 1 or method_number > 12:
            raise serializers.ValidationError({'method_number': 'Номер методпакета должен быть от 1 до 12.'})
        if self.instance and self.instance.subject_id == subject.id and self.instance.method_number == method_number:
            return attrs
        qs = MethodPackage.objects.filter(subject=subject, method_number=method_number)
        if self.instance:
            qs = qs.exclude(id=self.instance.id)
        if qs.exists():
            raise serializers.ValidationError({'method_number': 'Для этого предмета такой номер уже занят.'})
        return attrs

    class Meta:
        model = MethodPackage
        fields = ['id', 'subject', 'subject_name', 'method_number', 'title', 'description', 'material_url', 'content_blocks', 'attachment']


class LessonTopicSerializer(serializers.ModelSerializer):
    subject_name = serializers.CharField(source='subject.name', read_only=True)
    method_package_title = serializers.CharField(source='method_package.title', read_only=True)

    class Meta:
        model = LessonTopic
        fields = ['id', 'name', 'subject', 'subject_name', 'method_package', 'method_package_title']


class ScheduleSlotSerializer(serializers.ModelSerializer):
    weekday = serializers.IntegerField(read_only=True)
    lesson_topic = LessonTopicSerializer(read_only=True)
    lesson_topic_id = serializers.PrimaryKeyRelatedField(
        source='lesson_topic',
        queryset=LessonTopic.objects.all(),
        write_only=True,
        allow_null=True,
        required=False,
    )
    method_package = MethodPackageSerializer(read_only=True)
    method_package_id = serializers.PrimaryKeyRelatedField(
        source='method_package',
        queryset=MethodPackage.objects.all(),
        write_only=True,
        allow_null=True,
        required=False,
    )

    occurrences_count = serializers.IntegerField(write_only=True, required=False, min_value=1, max_value=52, default=6)
    subject_id = serializers.IntegerField(write_only=True, required=False, min_value=1)
    start_method_number = serializers.IntegerField(write_only=True, required=False, min_value=1, max_value=12, default=1)
    apply_from_lesson_number = serializers.IntegerField(write_only=True, required=False, min_value=1)

    class Meta:
        model = ScheduleSlot
        fields = [
            'id',
            'lesson_date',
            'lesson_topic',
            'lesson_topic_id',
            'weekday',
            'lesson_number',
            'start_time',
            'duration_minutes',
            'method_package',
            'method_package_id',
            'subject_id',
            'start_method_number',
            'apply_from_lesson_number',
            'group',
            'moved_from_date',
            'occurrences_count',
        ]


class HolidaySerializer(serializers.ModelSerializer):
    group_name = serializers.CharField(source='group.name', read_only=True)

    class Meta:
        model = Holiday
        fields = ['id', 'date', 'title', 'group', 'group_name', 'created_at']


class _PIIRedactingSerializer(serializers.ModelSerializer):
    """
    Базовый класс для Teacher/Parent/Student.
    initial_password — отдаётся только при создании или в админской таблице ролей.
    email/phone — отдаются только тому, кто видит PII (или самому пользователю про себя).
    """
    pii_fields = ('email', 'phone')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        user = getattr(request, 'user', None)

        show_initial_password = bool(self.context.get('show_initial_password'))
        # В обычных API-ответах initial_password скрыт; админская таблица ролей включает его отдельным контекстом.
        if not ((show_initial_password and _can_see_initial_password(user)) or (_is_create_response(self) and _can_see_pii(user))):
            if 'initial_password' in data:
                data['initial_password'] = ''

        # email/phone — только своим (про себя) или admin/methodist/manager.
        if not (_can_see_pii(user) or _is_self(user, instance)):
            for field in self.pii_fields:
                if field in data:
                    data[field] = ''

        return data


class TeacherSerializer(_PIIRedactingSerializer):
    groups = serializers.PrimaryKeyRelatedField(queryset=Group.objects.all(), many=True, required=False)
    username = serializers.CharField(source='user.username', read_only=True)
    initial_password = serializers.CharField(read_only=True)

    def validate_phone(self, value):
        return _normalize_phone(value)

    def validate_email(self, value):
        return _normalize_email(value)

    class Meta:
        model = Teacher
        fields = ['id', 'first_name', 'last_name', 'email', 'phone', 'groups', 'username', 'initial_password']


class ParentSerializer(_PIIRedactingSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    initial_password = serializers.CharField(read_only=True)

    def validate_phone(self, value):
        return _normalize_phone(value)

    def validate_email(self, value):
        return _normalize_email(value)

    class Meta:
        model = Parent
        fields = ['id', 'first_name', 'last_name', 'phone', 'email', 'username', 'initial_password']


class StudentSerializer(_PIIRedactingSerializer):
    parents = serializers.PrimaryKeyRelatedField(queryset=Parent.objects.all(), many=True, required=False)
    parents_detail = ParentSerializer(source='parents', many=True, read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    initial_password = serializers.CharField(read_only=True)
    group_name = serializers.CharField(source='group.name', read_only=True)
    # У студента нет email/phone, но есть notes — это потенциально чувствительная инфа.
    pii_fields = ('notes',)

    class Meta:
        model = Student
        fields = [
            'id',
            'first_name',
            'last_name',
            'notes',
            'group',
            'group_name',
            'parents',
            'parents_detail',
            'username',
            'initial_password',
        ]


class GroupSerializer(serializers.ModelSerializer):
    teachers = TeacherSerializer(many=True, read_only=True)
    students = StudentSerializer(many=True, read_only=True)

    class Meta:
        model = Group
        fields = ['id', 'name', 'description', 'teachers', 'students']


class ChatRoomSerializer(serializers.ModelSerializer):
    group_name = serializers.CharField(source='group.name', read_only=True)
    room_label = serializers.CharField(source='get_room_type_display', read_only=True)
    direct_user_a = serializers.IntegerField(source='direct_user_a_id', read_only=True)
    direct_user_b = serializers.IntegerField(source='direct_user_b_id', read_only=True)
    direct_label = serializers.SerializerMethodField()

    class Meta:
        model = ChatRoom
        fields = ['id', 'group', 'group_name', 'room_type', 'room_label', 'direct_user_a', 'direct_user_b', 'direct_label', 'created_at']

    def get_direct_label(self, obj):
        if obj.room_type != 'direct':
            return ''
        request = self.context.get('request')
        current_id = getattr(getattr(request, 'user', None), 'id', None)
        other = obj.direct_user_b if obj.direct_user_a_id == current_id else obj.direct_user_a
        if not other:
            return 'Личный чат'
        teacher = getattr(other, 'teacher_profile', None)
        if teacher:
            return f"{teacher.last_name} {teacher.first_name}".strip() or other.get_username()
        parent = getattr(other, 'parent_profile', None)
        if parent:
            return f"{parent.last_name} {parent.first_name}".strip() or other.get_username()
        student = getattr(other, 'student_profile', None)
        if student:
            return f"{student.last_name} {student.first_name}".strip() or other.get_username()
        return other.get_username() or 'Личный чат'


class MessageSerializer(serializers.ModelSerializer):
    room_type = serializers.CharField(source='room.room_type', read_only=True)
    sender_user = serializers.IntegerField(source='sender_id', read_only=True)
    attachment_url = serializers.SerializerMethodField()
    # Эти три поля отдаются перешифрованными транспортным ключом, чтобы plaintext
    # не светился в Network DevTools. Клиент расшифровывает их через Web Crypto API
    # (см. messenger/static/messenger/transport_crypto.js).
    text = serializers.SerializerMethodField()
    sender_name = serializers.SerializerMethodField()
    attachment_name = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            'id',
            'group',
            'room',
            'room_type',
            'sender_user',
            'sender_type',
            'sender_name',
            'text',
            'attachment',
            'attachment_name',
            'attachment_url',
            'created_at',
        ]
        read_only_fields = ['group', 'room', 'room_type', 'sender_type']

    def get_text(self, obj):
        return transport_encrypt_str(obj.text or '')

    def get_sender_name(self, obj):
        return transport_encrypt_str(obj.sender_name or '')

    def get_attachment_name(self, obj):
        return transport_encrypt_str(obj.attachment_name or '')

    def get_attachment_url(self, obj):
        if not obj.attachment:
            return ''
        path = f'/api/messages/{obj.id}/attachment/'
        request = self.context.get('request')
        if request:
            return request.build_absolute_uri(path)
        return path


class EventSerializer(serializers.ModelSerializer):
    group = serializers.PrimaryKeyRelatedField(queryset=Group.objects.all(), required=False, allow_null=True)
    group_name = serializers.SerializerMethodField()

    def get_group_name(self, obj):
        return obj.group.name if obj.group_id else 'Все группы'

    class Meta:
        model = Event
        fields = [
            'id',
            'group',
            'group_name',
            'title',
            'description',
            'event_date',
            'media_type',
            'media_url',
            'created_at',
        ]


class FeedPostSerializer(serializers.ModelSerializer):
    group = serializers.PrimaryKeyRelatedField(queryset=Group.objects.all(), required=False, allow_null=True)
    group_name = serializers.SerializerMethodField()

    def get_group_name(self, obj):
        return obj.group.name if obj.group_id else 'Все группы'

    class Meta:
        model = FeedPost
        fields = [
            'id',
            'group',
            'group_name',
            'author_name',
            'text',
            'media_type',
            'media_url',
            'created_at',
        ]


class MethodAssignmentSerializer(serializers.ModelSerializer):
    method_title = serializers.CharField(source='method_package.title', read_only=True)
    method_number = serializers.IntegerField(source='method_package.method_number', read_only=True)
    method_subject = serializers.IntegerField(source='method_package.subject_id', read_only=True)
    method_subject_name = serializers.CharField(source='method_package.subject.name', read_only=True)
    teacher_name = serializers.SerializerMethodField()
    teacher_username = serializers.CharField(source='teacher.user.username', read_only=True)
    granted_by_username = serializers.CharField(source='granted_by.username', read_only=True)

    def get_teacher_name(self, obj):
        return f"{obj.teacher.last_name} {obj.teacher.first_name}".strip()

    class Meta:
        model = MethodAssignment
        fields = [
            'id',
            'method_package',
            'method_title',
            'method_number',
            'method_subject',
            'method_subject_name',
            'teacher',
            'teacher_name',
            'teacher_username',
            'granted_by',
            'granted_by_username',
            'deadline',
            'can_edit',
            'status',
            'notes',
            'created_at',
        ]
        read_only_fields = ['granted_by']


class MethodAssignmentCommentSerializer(serializers.ModelSerializer):
    sender_username = serializers.CharField(source='sender.username', read_only=True)
    attachment_url = serializers.SerializerMethodField()

    class Meta:
        model = MethodAssignmentComment
        fields = [
            'id',
            'assignment',
            'sender',
            'sender_username',
            'sender_role',
            'sender_name',
            'text',
            'attachment',
            'attachment_name',
            'attachment_url',
            'created_at',
        ]
        read_only_fields = ['assignment', 'sender', 'sender_username', 'sender_role', 'sender_name', 'attachment', 'attachment_name', 'attachment_url', 'created_at']

    def get_attachment_url(self, obj):
        if not obj.attachment:
            return ''
        path = f'/api/method-assignment-comments/{obj.id}/attachment/'
        request = self.context.get('request')
        if request:
            return request.build_absolute_uri(path)
        return path


class GroupDetailSerializer(GroupSerializer):
    schedule = ScheduleSlotSerializer(many=True, read_only=True)

    class Meta(GroupSerializer.Meta):
        fields = GroupSerializer.Meta.fields + ['schedule']


class UserProfileSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username')
    email = serializers.EmailField(source='user.email', required=False, allow_blank=True)
    is_staff = serializers.BooleanField(source='user.is_staff', read_only=True)
    password = serializers.CharField(write_only=True, required=False, allow_blank=False)
    role_name = serializers.SerializerMethodField()

    class Meta:
        model = UserProfile
        fields = ['id', 'username', 'email', 'password', 'role', 'role_name', 'is_staff']

    def get_role_name(self, obj):
        role = AppRole.objects.filter(key=obj.role).first()
        if role:
            return role.name
        return dict(UserProfile.ROLE_CHOICES).get(obj.role, obj.role)

    def validate_role(self, value):
        role = str(value or '').strip().lower()
        if not role:
            raise serializers.ValidationError('Роль обязательна.')
        if not AppRole.objects.filter(key=role).exists():
            raise serializers.ValidationError('Такой роли нет в справочнике ролей.')
        return role

    def create(self, validated_data):
        user_data = validated_data.pop('user', {})
        password = validated_data.pop('password', None)
        username = user_data.get('username')
        email = user_data.get('email', '')
        if not username:
            raise serializers.ValidationError({'username': 'Логин обязателен.'})
        if User.objects.filter(username=username).exists():
            raise serializers.ValidationError({'username': 'Пользователь с таким логином уже существует.'})
        if not password:
            raise serializers.ValidationError({'password': 'Пароль обязателен при создании.'})
        user = User.objects.create(username=username, email=email)
        user.set_password(password)
        user.save(update_fields=['password', 'email'])
        return UserProfile.objects.create(user=user, **validated_data)

    def update(self, instance, validated_data):
        user_data = validated_data.pop('user', {})
        password = validated_data.pop('password', None)
        user = instance.user

        username = user_data.get('username')
        if username and username != user.username:
            if User.objects.filter(username=username).exclude(id=user.id).exists():
                raise serializers.ValidationError({'username': 'Пользователь с таким логином уже существует.'})
            user.username = username

        if 'email' in user_data:
            user.email = user_data.get('email', '')
        if password:
            user.set_password(password)
        user.save()

        for key, value in validated_data.items():
            setattr(instance, key, value)
        instance.save()
        return instance


class AppRoleSerializer(serializers.ModelSerializer):
    users_count = serializers.SerializerMethodField()

    class Meta:
        model = AppRole
        fields = ['id', 'key', 'name', 'is_system', 'users_count', 'created_at']
        read_only_fields = ['is_system', 'users_count', 'created_at']

    def get_users_count(self, obj):
        return UserProfile.objects.filter(role=obj.key).count()

    def validate_key(self, value):
        key = str(value or '').strip().lower().replace(' ', '_')
        if not key:
            raise serializers.ValidationError('Код роли обязателен.')
        return key
