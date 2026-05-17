from django.contrib import admin
from django.db.models import Q

from .models import AppRole, Group, Teacher, Parent, Student, MethodPackage, ScheduleSlot, ChatRoom, ChatReadState, Message, Event, FeedPost, MethodAssignment, UserProfile, Holiday, Subject, LessonTopic


class EncryptedSearchAdmin(admin.ModelAdmin):
    """
    Поиск работает по двум видам полей:
    - encrypted_search_fields — зашифрованные поля; поиск через расшифровку in-Python.
        Поддерживается путь через точку, например 'teacher.last_name'.
    - plain_search_fields — обычные поля (например 'user__username'); используется ORM __icontains.
    """
    encrypted_search_fields: list = []
    plain_search_fields: list = []

    @property
    def search_fields(self):
        # Непустой кортеж нужен Django, чтобы отрисовать поле поиска в списке.
        return ('id',) if (self.encrypted_search_fields or self.plain_search_fields) else ()

    def get_search_results(self, request, queryset, search_term):
        if not search_term:
            return queryset, False
        term = search_term.lower()

        plain_q = Q()
        for field in self.plain_search_fields:
            plain_q |= Q(**{f'{field}__icontains': search_term})
        plain_qs = queryset.filter(plain_q) if self.plain_search_fields else queryset.none()

        enc_ids = []
        if self.encrypted_search_fields:
            for obj in queryset.iterator():
                for field in self.encrypted_search_fields:
                    val = obj
                    for part in field.split('.'):
                        val = getattr(val, part, None)
                        if val is None:
                            break
                    if val is None:
                        continue
                    if term in str(val).lower():
                        enc_ids.append(obj.pk)
                        break
        enc_qs = queryset.filter(pk__in=enc_ids) if enc_ids else queryset.none()

        if self.plain_search_fields and self.encrypted_search_fields:
            return (plain_qs | enc_qs).distinct(), False
        if self.encrypted_search_fields:
            return enc_qs, False
        return plain_qs, False


@admin.register(Group)
class GroupAdmin(admin.ModelAdmin):
    list_display = ('name', 'description')
    search_fields = ('name',)


@admin.register(Teacher)
class TeacherAdmin(EncryptedSearchAdmin):
    list_display = ('last_name', 'first_name', 'email', 'username', 'initial_password')
    encrypted_search_fields = ['last_name', 'first_name', 'email', 'phone']
    plain_search_fields = ['user__username']
    filter_horizontal = ('groups',)
    readonly_fields = ('user', 'initial_password')


@admin.register(Parent)
class ParentAdmin(EncryptedSearchAdmin):
    list_display = ('last_name', 'first_name', 'phone', 'email', 'username', 'initial_password')
    encrypted_search_fields = ['last_name', 'first_name', 'email', 'phone']
    plain_search_fields = ['user__username']
    readonly_fields = ('user', 'initial_password')


@admin.register(Student)
class StudentAdmin(EncryptedSearchAdmin):
    list_display = ('last_name', 'first_name', 'group', 'username', 'initial_password')
    encrypted_search_fields = ['last_name', 'first_name']
    plain_search_fields = ['user__username']
    list_filter = ('group',)
    filter_horizontal = ('parents',)
    readonly_fields = ('user', 'initial_password')


@admin.register(MethodPackage)
class MethodPackageAdmin(admin.ModelAdmin):
    list_display = ('title', 'subject', 'material_url')
    search_fields = ('title', 'subject__name')


@admin.register(ScheduleSlot)
class ScheduleSlotAdmin(admin.ModelAdmin):
    list_display = ('group', 'lesson_date', 'weekday', 'lesson_number', 'start_time', 'method_package', 'moved_from_date')
    list_filter = ('group', 'weekday', 'lesson_date')


@admin.register(Holiday)
class HolidayAdmin(admin.ModelAdmin):
    list_display = ('date', 'title', 'group', 'created_at')
    list_filter = ('group', 'date')


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ('name',)
    search_fields = ('name',)


@admin.register(LessonTopic)
class LessonTopicAdmin(admin.ModelAdmin):
    list_display = ('name', 'subject', 'method_package')
    list_filter = ('subject',)
    search_fields = ('name', 'subject__name', 'method_package__title')


@admin.register(ChatRoom)
class ChatRoomAdmin(admin.ModelAdmin):
    list_display = ('group', 'room_type', 'created_at')
    list_filter = ('room_type', 'group')


@admin.register(ChatReadState)
class ChatReadStateAdmin(admin.ModelAdmin):
    list_display = ('user', 'room', 'last_read_message', 'updated_at')
    list_filter = ('room__group', 'room__room_type')
    search_fields = ('user__username',)


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('group', 'room', 'sender_name', 'sender_type', 'text_preview', 'attachment_name', 'created_at')
    list_filter = ('group', 'room__room_type', 'sender_type')
    # search_fields оставлено непустым только чтобы Django показал поле поиска;
    # реальная фильтрация — в get_search_results (по расшифрованным значениям).
    search_fields = ('id',)

    def text_preview(self, obj):
        text = obj.text or ''
        return (text[:60] + '…') if len(text) > 60 else text
    text_preview.short_description = 'Сообщение'

    def get_search_results(self, request, queryset, search_term):
        if not search_term:
            return queryset, False
        term = search_term.lower()
        matching_ids = [
            msg.pk for msg in queryset.only('id', 'text', 'sender_name', 'attachment_name').iterator()
            if term in (msg.text or '').lower()
            or term in (msg.sender_name or '').lower()
            or term in (msg.attachment_name or '').lower()
        ]
        return queryset.filter(pk__in=matching_ids), False


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ('title', 'group', 'event_date', 'media_type', 'created_at')
    list_filter = ('group', 'media_type')
    search_fields = ('title', 'description')


@admin.register(FeedPost)
class FeedPostAdmin(admin.ModelAdmin):
    list_display = ('author_name', 'group', 'media_type', 'created_at')
    list_filter = ('group', 'media_type')
    search_fields = ('author_name', 'text')


@admin.register(MethodAssignment)
class MethodAssignmentAdmin(EncryptedSearchAdmin):
    list_display = ('method_package', 'teacher', 'deadline', 'status', 'can_edit', 'granted_by')
    list_filter = ('status', 'can_edit', 'deadline')
    encrypted_search_fields = ['teacher.last_name', 'teacher.first_name']
    plain_search_fields = ['method_package__title', 'teacher__user__username']


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'role')
    list_filter = ('role',)


@admin.register(AppRole)
class AppRoleAdmin(admin.ModelAdmin):
    list_display = ('name', 'key', 'is_system', 'created_at')
    search_fields = ('name', 'key')
    list_filter = ('is_system',)
