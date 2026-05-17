"""
Permission-классы для DRF. Логика ролевой модели вынесена сюда, чтобы не дублировать
в каждом ViewSet.

Принципы:
- Чтение (GET/HEAD/OPTIONS) для аутентифицированного пользователя — допускается на уровне
  permission'а, реальная фильтрация делается в `get_queryset()` каждого ViewSet.
- Запись (POST/PUT/PATCH/DELETE) для большинства сущностей — только staff-роли
  (admin/methodist/manager) или Django staff.
- Granular-сценарии (например, teacher редактирует свой method-package) остаются
  внутри `perform_create/update/destroy` соответствующих ViewSet — этот модуль их
  не подменяет, только не мешает.
"""
from rest_framework.permissions import BasePermission, SAFE_METHODS


STAFF_ROLES = frozenset({'admin', 'methodist', 'manager'})


def get_role(user) -> str:
    if not user or not getattr(user, 'is_authenticated', False):
        return ''
    profile = getattr(user, 'profile', None)
    role = getattr(profile, 'role', '') if profile else ''
    if role:
        return role
    if user.is_staff:
        return 'admin'
    return ''


def is_staff_role(user) -> bool:
    """admin/methodist/manager или Django is_staff."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if user.is_staff:
        return True
    return get_role(user) in STAFF_ROLES


class IsStaffRole(BasePermission):
    """Только admin/methodist/manager + Django staff."""

    def has_permission(self, request, view):
        return is_staff_role(request.user)


class StaffWriteOrAuthRead(BasePermission):
    """
    Все аутентифицированные могут читать (GET/HEAD/OPTIONS); фактическая
    фильтрация по доступу — в `get_queryset()` ViewSet'а.
    Писать (POST/PUT/PATCH/DELETE) могут только staff-роли.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not getattr(user, 'is_authenticated', False):
            return False
        if request.method in SAFE_METHODS:
            return True
        return is_staff_role(user)


class SocialContentPermission(BasePermission):
    """
    События и лента:
    - читать могут все авторизованные с фильтрацией queryset'ом;
    - создавать могут менеджер/преподаватель и staff-роли;
    - редактировать/удалять могут только staff-роли.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not getattr(user, 'is_authenticated', False):
            return False
        if request.method in SAFE_METHODS:
            return True
        role = get_role(user)
        if request.method == 'POST':
            return is_staff_role(user) or role == 'teacher'
        return is_staff_role(user)


class IsMethodistOrAdmin(BasePermission):
    """admin/methodist + Django staff. Менеджер не входит."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not getattr(user, 'is_authenticated', False):
            return False
        if user.is_staff:
            return True
        return get_role(user) in {'admin', 'methodist'}
