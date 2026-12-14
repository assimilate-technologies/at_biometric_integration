# at_biometric_integration/utils/checkin_notifications.py
"""Email alerts for missed Employee Check-in / Check-out.

- 10:45 AM : employees with NO IN check-in today  -> "Missed Check-in" email
- 11:00 PM : employees with IN but NO OUT today   -> "Missed Check-out" email

Recipient: Employee.company_email, falling back to Employee.personal_email.

Skips when:
- Employee.custom_exclude_from_checkin_notification is checked
- Employee.status is not "Active" (only Active employees are evaluated)
- the Employee's linked User account is disabled (no email for disabled users)
- weekend (Saturday / Sunday) or holiday - both crons return before any mail
- Attendance for the date is "On Leave" or "Work From Home"
  (or an approved Leave Application / WFH regularization exists)

Dynamic content: when a Notification named NOTIFICATIONS[alert_type] exists
(created in Setup > Notifications, Document Type = Employee), that Notification
is triggered instead of the built-in email body. The template/condition can use
    doc.<employee field>, doc.alert_date, doc.alert_type,
    doc.alert_shift_start, doc.alert_shift_end
If no such Notification exists, the built-in email below is used.

Controlled by Attendance Settings > Enable Checkin/Checkout Email Alerts.
"""
import frappe
from frappe.utils import formatdate, getdate, nowdate

from at_biometric_integration.utils.helpers import (
    get_leave_status,
    is_holiday,
    is_weekend,
)

SHIFT_START = "09:30 AM"
SHIFT_END = "06:30 PM"

# Names of the Notification documents to trigger (Setup > Notifications).
# A missing name falls back to the built-in email below.
NOTIFICATIONS = {
    "checkin": "Missed Check-in",
    "checkout": "Missed Check-out",
}

EMPLOYEE_FIELDS = [
    "name",
    "employee_name",
    "company_email",
    "personal_email",
    "user_id",
    "status",
]


def _employee_fields():
    """Employee fields for the alert queries.

    `custom_exclude_from_checkin_notification` is only requested when the
    Custom Field exists (created by the add_exclude_from_checkin_notification_field
    patch) so the cron does not break before `bench migrate` runs.
    """
    fields = list(EMPLOYEE_FIELDS)
    if frappe.db.exists(
        "Custom Field",
        {
            "dt": "Employee",
            "fieldname": "custom_exclude_from_checkin_notification",
        },
    ):
        fields.append("custom_exclude_from_checkin_notification")
    return fields


def _alerts_enabled():
    try:
        return bool(
            frappe.db.get_single_value(
                "Attendance Settings", "enable_checkin_email_alerts"
            )
        )
    except Exception:
        return False


def _already_sent(alert_type, day, emp_name):
    """Per-employee, per-day dedupe so a partial failure can retry safely."""
    return bool(
        frappe.cache().get_value(f"checkin_alert::{alert_type}::{emp_name}::{day}")
    )


def _mark_sent(alert_type, day, emp_name):
    frappe.cache().set_value(
        f"checkin_alert::{alert_type}::{emp_name}::{day}",
        1,
        expires_in_sec=90000,  # ~25 hours
    )


def _user_is_disabled(user_id):
    """True when `user_id` exists as a User and that account is disabled."""
    if not user_id:
        return False
    try:
        enabled = frappe.db.get_value("User", user_id, "enabled")
    except Exception:
        return False
    return enabled is not None and not int(enabled)


def _is_disabled_email(email):
    """True when `email` is the address of a disabled User account.

    Addresses with no matching User (external mailboxes, aliases) are kept.
    """
    email = (email or "").strip()
    if not email:
        return False
    try:
        enabled = frappe.db.get_value(
            "User",
            {"email": ["in", [email, email.lower()]]},
            "enabled",
        )
    except Exception:
        return False
    return enabled is not None and not int(enabled)


def _drop_disabled_users(emails):
    """Filter out addresses that belong to a disabled User account."""
    return [
        email
        for email in (emails or [])
        if (email or "").strip() and not _is_disabled_email(email)
    ]


def _skip_reason(emp, day):
    """Return a reason string when the employee should NOT be alerted today.

    `emp` is the Employee row (or just the employee name as a string).
    """
    if isinstance(emp, str):
        emp_name = emp
        excluded = False
    else:
        emp_name = emp.get("name")
        excluded = bool(emp.get("custom_exclude_from_checkin_notification"))

    # Employee master: Exclude From Checkin Notification
    if excluded:
        return "excluded from checkin notification"

    # Employee master: only Active employees are alerted
    status = None if isinstance(emp, str) else emp.get("status")
    if status and status != "Active":
        return "inactive employee"

    # Linked User account disabled -> never email this employee
    if not isinstance(emp, str) and _user_is_disabled(emp.get("user_id")):
        return "disabled user"

    if is_weekend(day):
        return "weekend"
    if is_holiday(emp_name, day):
        return "holiday"

    # Attendance for the date: On Leave / Work From Home
    attendance_status = _get_attendance_skip_status(emp_name, day)
    if attendance_status:
        return f"attendance {attendance_status}"

    leave_status = get_leave_status(emp_name, day)
    if leave_status and leave_status[0]:
        return "on leave"
    if _has_wfh(emp_name, day):
        return "work from home"
    return None


def _get_attendance_skip_status(emp_name, day):
    """Return the Attendance status for `emp_name` on `day` when it is
    'On Leave' or 'Work From Home', otherwise None.

    Draft and submitted attendance count; cancelled (docstatus 2) does not.
    """
    try:
        return frappe.db.get_value(
            "Attendance",
            {
                "employee": emp_name,
                "attendance_date": day,
                "status": ["in", ["On Leave", "Work From Home"]],
                "docstatus": ["!=", 2],
            },
            "status",
        )
    except Exception:
        frappe.log_error(
            title=f"Checkin Alert Attendance Lookup Error: {emp_name}",
            message=frappe.get_traceback(),
        )
        return None


def _has_wfh(emp_name, day):
    try:
        from at_biometric_integration.utils.attendance_processing import (
            _get_wfh_reg_for_date,
        )

        return bool(_get_wfh_reg_for_date(emp_name, day))
    except Exception:
        return False


def _get_employee_email(emp):
    company_email = (emp.get("company_email") or "").strip()
    if company_email:
        return company_email
    return (emp.get("personal_email") or "").strip()


def _send(email, subject, message):
    frappe.sendmail(
        recipients=[email],
        subject=subject,
        message=message,
        now=False,  # queued via Email Queue
    )


def _send_notification(alert_type, emp, day):
    """Trigger the Notification document configured for `alert_type`.

    Returns:
        "sent"          -> Notification triggered (recipients come from the
                           Notification's Recipients table)
        "no-recipients" -> Notification exists but resolves to no email
                           address for this employee
        "skipped"       -> Notification exists but is disabled / its Condition
                           is not met -> send nothing at all
        None            -> no Notification with that name -> caller falls back
                           to the built-in email
    """
    name = NOTIFICATIONS.get(alert_type)
    if not name or not frappe.db.exists("Notification", name):
        return None

    alert = frappe.get_doc("Notification", name)
    if not alert.enabled:
        return "skipped"

    from frappe.email.doctype.notification.notification import get_context

    # Document Type of the Notification must be Employee.
    doc = frappe.get_doc("Employee", emp.get("name"))
    # Extra variables available in the template / condition:
    #   {{ doc.alert_date }}, {{ doc.alert_type }},
    #   {{ doc.alert_shift_start }}, {{ doc.alert_shift_end }}
    doc.alert_date = str(day)
    doc.alert_type = alert_type
    doc.alert_shift_start = SHIFT_START
    doc.alert_shift_end = SHIFT_END

    context = get_context(doc)

    if alert.condition and not frappe.safe_eval(
        alert.condition, None, context
    ):
        return "skipped"

    if alert.channel == "Email":
        recipients, cc, bcc = alert.get_list_of_recipients(doc, context)
        # Never mail a disabled User account.
        recipients = _drop_disabled_users(recipients)
        cc = _drop_disabled_users(cc)
        bcc = _drop_disabled_users(bcc)
        if not (recipients or cc or bcc):
            return "no-recipients"
        # Notification.send() resolves recipients again internally, so hand it
        # the already-filtered lists (the instance attribute shadows the method).
        alert.get_list_of_recipients = lambda _doc, _ctx: (
            recipients,
            cc,
            bcc,
        )

    alert.send(doc)
    return "sent"


def send_missed_checkin_notifications():
    """Cron: 45 10 * * * — alert employees who have not logged in today."""
    if not _alerts_enabled():
        return {"enabled": False}

    day = getdate(nowdate())
    summary = {
        "date": str(day),
        "sent": 0,
        "notification": 0,
        "skipped": 0,
        "no_email": 0,
        "errors": 0,
    }

    if is_weekend(day):
        return summary

    employees = frappe.get_all(
        "Employee",
        filters={"status": "Active"},
        fields=_employee_fields(),
    )
    # Employees who already have an IN check-in today
    checked_in = set(
        frappe.get_all(
            "Employee Checkin",
            filters={
                "log_type": "IN",
                "time": ["between", [f"{day} 00:00:00", f"{day} 23:59:59"]],
            },
            pluck="employee",
        )
    )

    date_label = formatdate(day, "dd-MM-yyyy")
    for emp in employees:
        try:
            if emp.name in checked_in:
                continue
            if _already_sent("checkin", day, emp.name):
                continue
            if _skip_reason(emp, day):
                summary["skipped"] += 1
                continue

            result = _send_notification("checkin", emp, day)
            if result == "no-recipients":
                summary["no_email"] += 1
                continue
            if result:
                if result == "sent":
                    summary["notification"] += 1
                else:
                    summary["skipped"] += 1
                _mark_sent("checkin", day, emp.name)
                continue

            email = _get_employee_email(emp)
            if not email:
                summary["no_email"] += 1
                continue

            _send(
                email,
                f"Missed Check-in - {date_label}",
                _render_body(
                    emp.employee_name or emp.name,
                    "Missed Check-in (Login)",
                    (
                        f"We could not find your <b>check-in (login)</b> for "
                        f"<b>{date_label}</b>."
                    ),
                    date_label,
                ),
            )
            _mark_sent("checkin", day, emp.name)
            summary["sent"] += 1
        except Exception:
            summary["errors"] += 1
            frappe.log_error(
                title=f"Missed Check-in Email Error: {emp.name}",
                message=frappe.get_traceback(),
            )

    frappe.db.commit()
    return summary


def send_missed_checkout_notifications():
    """Cron: 0 23 * * * — alert employees who logged in but never logged out."""
    if not _alerts_enabled():
        return {"enabled": False}

    day = getdate(nowdate())
    summary = {
        "date": str(day),
        "sent": 0,
        "notification": 0,
        "skipped": 0,
        "no_email": 0,
        "errors": 0,
    }

    if is_weekend(day):
        return summary

    checkins = frappe.get_all(
        "Employee Checkin",
        filters={"time": ["between", [f"{day} 00:00:00", f"{day} 23:59:59"]]},
        fields=["employee", "log_type"],
    )
    in_emps = {c.employee for c in checkins if (c.log_type or "").upper() == "IN"}
    out_emps = {c.employee for c in checkins if (c.log_type or "").upper() == "OUT"}
    # Logged in, but never logged out
    missing_out = in_emps - out_emps
    if not missing_out:
        return summary

    employees = frappe.get_all(
        "Employee",
        filters={"status": "Active", "name": ["in", list(missing_out)]},
        fields=_employee_fields(),
    )

    date_label = formatdate(day, "dd-MM-yyyy")
    for emp in employees:
        try:
            if _already_sent("checkout", day, emp.name):
                continue
            if _skip_reason(emp, day):
                summary["skipped"] += 1
                continue

            result = _send_notification("checkout", emp, day)
            if result == "no-recipients":
                summary["no_email"] += 1
                continue
            if result:
                if result == "sent":
                    summary["notification"] += 1
                else:
                    summary["skipped"] += 1
                _mark_sent("checkout", day, emp.name)
                continue

            email = _get_employee_email(emp)
            if not email:
                summary["no_email"] += 1
                continue

            _send(
                email,
                f"Missed Check-out - {date_label}",
                _render_body(
                    emp.employee_name or emp.name,
                    "Missed Check-out (Logout)",
                    (
                        f"You checked in on <b>{date_label}</b> but we could not "
                        f"find your <b>check-out (logout)</b> before the shift "
                        f"ended at <b>{SHIFT_END}</b>."
                    ),
                    date_label,
                ),
            )
            _mark_sent("checkout", day, emp.name)
            summary["sent"] += 1
        except Exception:
            summary["errors"] += 1
            frappe.log_error(
                title=f"Missed Check-out Email Error: {emp.name}",
                message=frappe.get_traceback(),
            )

    frappe.db.commit()
    return summary


def _render_body(emp_name, title, detail, date_label):
    return f"""
    <div style="font-family: Arial, Helvetica, sans-serif; color:#333;">
      <h2 style="color:#c0392b;">{title}</h2>
      <p>Dear {emp_name},</p>
      <p>{detail}</p>
      <p>
        Shift Timing: <b>{SHIFT_START} to {SHIFT_END}</b><br/>
        Date: <b>{date_label}</b>
      </p>
      <p>
        If you have already completed this action, please ignore this email.
        Otherwise please complete it at the earliest or raise an Attendance
        Regularization.
      </p>
      <p>Regards,<br/>HR Team</p>
    </div>
    """
