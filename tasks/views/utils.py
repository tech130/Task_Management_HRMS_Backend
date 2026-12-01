# Not endpoints — internal helpers reused everywhere. These should be imported by every other file, so they belong in a shared module.

def _is_admin(request):
    # request.user is a SimplePrincipal wrapping either Admin or Employee
    # (see accounts/authentication.py) — .role is "admin" or "employee".
    return getattr(request.user, "role", None) == "admin"


def _current_employee(request):
    """Returns the logged-in Employee, or None if the caller isn't an employee."""
    if getattr(request.user, "role", None) != "employee":
        return None
    return request.user.instance

def _current_admin(request):
    if getattr(request.user, "role", None) != "admin":
        return None
    return request.user.instance

def _current_task_actor(request):
    """('employee', instance) or ('admin', instance) or (None, None) — whoever's logged in."""
    employee = _current_employee(request)
    if employee is not None:
        return "employee", employee
    admin = _current_admin(request)
    if admin is not None:
        return "admin", admin
    return None, None

def _is_task_assignee(request, task):
    """True if the logged-in principal is who this task is actually assigned to."""
    kind, actor = _current_task_actor(request)
    if kind == "employee":
        return task.assigned_to_id == actor.id
    if kind == "admin":
        return task.assigned_to_admin_id == actor.id
    return False

def _is_tl(request):
    employee = _current_employee(request)
    from accounts.models import is_team_lead_role
    return bool(employee and employee.is_active and is_team_lead_role(employee.role))

def _can_manage_tasks(request):
    """Admin-only."""
    return _is_admin(request)

def _owns_task_for_management(request, task):
    """Admin-only."""
    return _is_admin(request)

def _can_review_task(request, task):
    """Admins can review all tasks; TLs can review tasks assigned to direct reports."""
    if _is_admin(request):
        return True
    employee = _current_employee(request)
    return bool(
        employee
        and _is_tl(request)
        and task.assigned_to_id
        and task.assigned_to.belong_to_tl_id == employee.id
    )


def _prepare_cross_department_approval(task_or_definition, source_department, assignee):
    """Mark cross-department TL-created work pending and route it by today's check-in."""
    if not assignee or not source_department or source_department.strip().casefold() == (assignee.department or "").strip().casefold():
        return None

    from accounts.models import Employee
    from attendance.models import Attendance
    from django.db.models import Case, IntegerField, Value, When

    team_leads = list(Employee.objects.filter(
        department__iexact=assignee.department,
        is_active=True,
        role__iregex=r"^(tl([ -]?[12])?|team lead([ -]?[12])?)$",
    ).annotate(
        _tl_order=Case(
            When(role__iregex=r"^(tl[ -]?1|team lead[ -]?1)$", then=Value(0)),
            When(role__iregex=r"^(tl[ -]?2|team lead[ -]?2)$", then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    ).order_by("_tl_order", "id")[:2])
    if not team_leads:
        return None

    from django.utils import timezone
    today = timezone.localdate()
    tl1_checked_in = Attendance.objects.filter(
        employee=team_leads[0], date=today, in_time__isnull=False,
    ).exists()
    recipient = team_leads[0] if tl1_checked_in or len(team_leads) == 1 else team_leads[1]

    task_or_definition.source_department = source_department.strip()
    task_or_definition.cross_department_approval = "pending"
    task_or_definition.approval_tl = recipient
    return recipient


def timezone_now():
    from django.utils import timezone
    return timezone.now()

# tasks/views/utils.py — add this

def task_list_queryset():
    """
    Base queryset for every view that returns TaskListSerializer output.
    Kills the N+1s that TaskListSerializer's SerializerMethodFields cause:
    assignee_name/role, department_name, assigned_by_name, has_active_session,
    attachments — each would otherwise be a separate query per row.
    """
    from django.db.models import Exists, OuterRef
    from ..models import Task, TimerSession

    return (
        Task.objects
        .select_related(
            "assigned_to", "assigned_to__belong_to_tl", "assigned_to_admin", "approval_tl",
            "assigned_by_admin", "assigned_by_employee", "reviewed_by_admin", "reviewed_by_employee",
            "created_by_admin", "created_by_employee",
        )
        .prefetch_related("attachments")
        .annotate(
            _has_active_session=Exists(
                TimerSession.objects.filter(task=OuterRef("pk"), end_time__isnull=True)
            )
        )
    )
    
from django.http import JsonResponse
from ..models import Task

def health_check(request):
    Task.objects.exists()   # tiny DB query — keeps Supabase awake too
    return JsonResponse({"status": "ok"})
