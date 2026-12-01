from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ..models import Task, Notification, RecurringTaskDefinition
from ..notification_utils import send_notification
from ..serializers import TaskListSerializer
from .utils import _current_employee, _is_tl, task_list_queryset


def _recurring_definition_row(definition):
    return {
        "id": -definition.id,
        "request_type": "recurring_definition",
        "task_id": f"RECURRING-{definition.id}",
        "sub_task_id": None,
        "task_name": definition.task_name,
        "task_details": definition.task_details,
        "department": definition.department,
        "source_department": definition.source_department,
        "assigned_to": definition.assigned_to_id,
        "assigned_to_name": definition.assignee_name,
        "assigned_date": definition.created_at.date().isoformat(),
        "due_date": None,
        "priority": definition.priority,
        "allotted_time": definition.allotted_time,
        "task_status": "pending_approval" if definition.cross_department_approval == "pending" else "not_started",
        "is_recurring": True,
        "cross_department_approval": definition.cross_department_approval,
        "approval_tl": definition.approval_tl_id,
        "approval_tl_name": definition.approval_tl.name if definition.approval_tl_id else None,
        "cross_department_decision_note": definition.cross_department_decision_note,
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def cross_department_requests(request):
    if not _is_tl(request):
        return Response({"detail": "Team Lead access is required."}, status=status.HTTP_403_FORBIDDEN)
    tasks = task_list_queryset().filter(
        cross_department_approval=Task.CrossDepartmentApproval.PENDING,
        approval_tl=_current_employee(request),
        recurring_source__isnull=True,
    ).order_by("assigned_date", "id")
    rows = TaskListSerializer(tasks, many=True).data
    definitions = RecurringTaskDefinition.objects.filter(
        cross_department_approval=Task.CrossDepartmentApproval.PENDING,
        approval_tl=_current_employee(request),
    ).select_related("assigned_to", "approval_tl").order_by("created_at")
    rows.extend(_recurring_definition_row(definition) for definition in definitions)
    return Response(rows)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def employee_cross_department_tasks(request):
    employee = _current_employee(request)
    if employee is None:
        return Response({"detail": "Employees only."}, status=status.HTTP_403_FORBIDDEN)
    state = request.query_params.get("state", "approved").strip().lower()
    if state not in ("approved", "pending"):
        return Response({"detail": "State must be approved or pending."}, status=status.HTTP_400_BAD_REQUEST)
    approval_state = Task.CrossDepartmentApproval.APPROVED if state == "approved" else Task.CrossDepartmentApproval.PENDING
    tasks = task_list_queryset().filter(
        assigned_to=employee,
        cross_department_approval=approval_state,
    )
    if state == "pending":
        tasks = tasks.filter(recurring_source__isnull=True)
    if state == "pending":
        tasks = tasks.select_related("approval_tl")
    rows = TaskListSerializer(tasks.order_by("-assigned_date", "-id"), many=True).data
    definitions = RecurringTaskDefinition.objects.filter(
        assigned_to=employee,
        cross_department_approval=approval_state,
    ).select_related("assigned_to", "approval_tl").order_by("-created_at")
    for definition in definitions:
        has_occurrences = definition.generated_tasks.exists()
        if state == "pending" or not has_occurrences:
            rows.append(_recurring_definition_row(definition))
    return Response(rows)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def decide_cross_department_request(request, pk):
    if not _is_tl(request):
        return Response({"detail": "Team Lead access is required."}, status=status.HTTP_403_FORBIDDEN)
    reviewer = _current_employee(request)
    task = get_object_or_404(Task.objects.select_related("assigned_to", "recurring_source"), pk=pk)
    if task.approval_tl_id != reviewer.id:
        return Response({"detail": "This approval request is assigned to another Team Lead."}, status=status.HTTP_403_FORBIDDEN)
    if task.cross_department_approval != Task.CrossDepartmentApproval.PENDING:
        return Response({"detail": "This request has already been decided."}, status=status.HTTP_400_BAD_REQUEST)

    decision = str(request.data.get("decision") or "").strip().lower()
    note = str(request.data.get("note") or "").strip()
    if decision not in ("approve", "reject"):
        return Response({"detail": "Decision must be approve or reject."}, status=status.HTTP_400_BAD_REQUEST)

    new_state = Task.CrossDepartmentApproval.APPROVED if decision == "approve" else Task.CrossDepartmentApproval.REJECTED
    now = timezone.now()
    task.cross_department_approval = new_state
    task.cross_department_approved_by = reviewer
    task.cross_department_decided_at = now
    task.cross_department_decision_note = note
    task.save(update_fields=[
        "cross_department_approval", "cross_department_approved_by",
        "cross_department_decided_at", "cross_department_decision_note",
    ])

    definition = task.recurring_source
    if definition:
        definition.cross_department_approval = new_state
        definition.cross_department_approved_by = reviewer
        definition.cross_department_decided_at = now
        definition.cross_department_decision_note = note
        update_fields = [
            "cross_department_approval", "cross_department_approved_by",
            "cross_department_decided_at", "cross_department_decision_note",
        ]
        if decision == "reject":
            definition.is_active = False
            update_fields.append("is_active")
        definition.save(update_fields=update_fields)
        definition.generated_tasks.filter(cross_department_approval=Task.CrossDepartmentApproval.PENDING).update(
            cross_department_approval=new_state,
            cross_department_approved_by=reviewer,
            cross_department_decided_at=now,
            cross_department_decision_note=note,
        )

    employee = task.assigned_to
    if employee:
        send_notification(
            recipient=employee,
            title="Cross-Department Task Approved" if decision == "approve" else "Cross-Department Task Rejected",
            message=(f"Your TL approved the task '{task.task_name}'. It is now available in External Task." if decision == "approve" else f"Your TL rejected the task '{task.task_name}'."),
            event_type=Notification.EventType.REQUEST_APPROVED if decision == "approve" else Notification.EventType.REQUEST_REJECTED,
            action_url="/employee/normal_tasks?tab=external",
            sender_name=reviewer.name,
        )
    return Response(TaskListSerializer(task).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def decide_cross_department_recurring_request(request, pk):
    if not _is_tl(request):
        return Response({"detail": "Team Lead access is required."}, status=status.HTTP_403_FORBIDDEN)
    reviewer = _current_employee(request)
    definition = get_object_or_404(RecurringTaskDefinition, pk=pk)
    if definition.approval_tl_id != reviewer.id:
        return Response({"detail": "This approval request is assigned to another Team Lead."}, status=status.HTTP_403_FORBIDDEN)
    if definition.cross_department_approval != Task.CrossDepartmentApproval.PENDING:
        return Response({"detail": "This request has already been decided."}, status=status.HTTP_400_BAD_REQUEST)
    decision = str(request.data.get("decision") or "").strip().lower()
    if decision not in ("approve", "reject"):
        return Response({"detail": "Decision must be approve or reject."}, status=status.HTTP_400_BAD_REQUEST)
    new_state = Task.CrossDepartmentApproval.APPROVED if decision == "approve" else Task.CrossDepartmentApproval.REJECTED
    now = timezone.now()
    note = str(request.data.get("note") or "").strip()
    definition.cross_department_approval = new_state
    definition.cross_department_approved_by = reviewer
    definition.cross_department_decided_at = now
    definition.cross_department_decision_note = note
    update_fields = [
        "cross_department_approval", "cross_department_approved_by",
        "cross_department_decided_at", "cross_department_decision_note",
    ]
    if decision == "reject":
        definition.is_active = False
        update_fields.append("is_active")
    definition.save(update_fields=update_fields)
    definition.generated_tasks.filter(cross_department_approval=Task.CrossDepartmentApproval.PENDING).update(
        cross_department_approval=new_state,
        cross_department_approved_by=reviewer,
        cross_department_decided_at=now,
        cross_department_decision_note=note,
    )
    if definition.assigned_to_id:
        send_notification(
            recipient=definition.assigned_to,
            title="Cross-Department Recurring Task Approved" if decision == "approve" else "Cross-Department Recurring Task Rejected",
            message=f"Your TL {'approved' if decision == 'approve' else 'rejected'} the recurring task '{definition.task_name}'.",
            event_type=Notification.EventType.REQUEST_APPROVED if decision == "approve" else Notification.EventType.REQUEST_REJECTED,
            action_url="/employee/normal_tasks?tab=external",
            sender_name=reviewer.name,
        )
    return Response(_recurring_definition_row(definition))
