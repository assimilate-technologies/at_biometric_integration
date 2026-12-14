import frappe


def execute():
    if not frappe.db.exists(
        "Custom Field",
        {"dt": "Employee", "fieldname": "custom_exclude_from_checkin_notification"}
    ):
        custom_field = frappe.get_doc({
            "doctype": "Custom Field",
            "dt": "Employee",
            "label": "Exclude From Checkin Notification",
            "fieldname": "custom_exclude_from_checkin_notification",
            "fieldtype": "Check",
            "insert_after": "custom_work_type",
            "default": "0"
        })

        custom_field.insert(ignore_permissions=True)

    frappe.clear_cache(doctype="Employee")
