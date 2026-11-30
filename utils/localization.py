from datetime import datetime

from flask import session
from flask_login import current_user
from utils.arabic_workspace import WORKSPACE_ARABIC
from utils.arabic_validation import VALIDATION_ARABIC
from utils.arabic_reporting import REPORTING_ARABIC


ARABIC = {
    "Account menu": "قائمة الحساب",
    "Actions": "الإجراءات",
    "Active": "نشط",
    "Administrator": "مسؤول النظام",
    "Agent integration": "تكامل الوكيل",
    "AI Agent": "وكيل الذكاء الاصطناعي",
    "Unknown platform": "منصة غير معروفة",
    "AI Bookings": "حجوزات الوكيل",
    "All customers": "كل العملاء",
    "All owners": "كل المسؤولين",
    "All sources": "كل المصادر",
    "All statuses": "كل الحالات",
    "All teams": "كل الفرق",
    "Analytics": "التحليلات",
    "Approval": "موافقة",
    "Approvals": "الموافقات",
    "Approve": "موافقة",
    "Approved": "تمت الموافقة",
    "Appearance": "المظهر",
    "Apply filters": "تطبيق عوامل التصفية",
    "Back": "رجوع",
    "Breadcrumb": "مسار التنقل",
    "Calendar": "التقويم",
    "Call": "مكالمة",
    "Cancelled": "ملغى",
    "Classification": "التصنيف",
    "Clear": "مسح",
    "Close": "إغلاق",
    "Close navigation": "إغلاق قائمة التنقل",
    "Closed Lost": "فرصة مفقودة",
    "Closed Won": "تم البيع",
    "Company workspace": "مساحة عمل الشركة",
    "Completed": "مكتمل",
    "Contacted": "تم التواصل",
    "Converted": "تاريخ التحويل",
    "Copy": "نسخ",
    "Create action": "إنشاء إجراء",
    "Create lead": "إضافة عميل محتمل",
    "Create task": "إنشاء مهمة",
    "CRM workspace": "مساحة إدارة العملاء",
    "Current workload": "العمل الحالي",
    "Customers": "العملاء",
    "Customers to Follow Up": "العملاء المطلوب متابعتهم",
    "Customers in your workspace": "العملاء في مساحة عملك",
    "Dark": "داكن",
    "Decision note": "ملاحظة القرار",
    "Denied": "مرفوض",
    "Deny": "رفض",
    "Employees": "الموظفون",
    "Follow Up": "متابعة",
    "Follow up": "متابعة",
    "Inbox": "صندوق الوارد",
    "Interested": "مهتم",
    "Interest": "الاهتمام",
    "Invalid username or password.": "اسم المستخدم أو كلمة المرور غير صحيحة.",
    "KPI Management": "إدارة مؤشرات الأداء",
    "Language": "اللغة",
    "Last interaction": "آخر تفاعل",
    "Lead": "عميل محتمل",
    "Lead profile": "ملف العميل",
    "Leads": "العملاء المحتملون",
    "Light": "فاتح",
    "Manager": "مدير",
    "Meeting": "اجتماع",
    "Message": "رسالة",
    "More actions": "المزيد من الإجراءات",
    "My Actions": "إجراءاتي",
    "My Approvals": "موافقاتي",
    "My Calendar": "تقويمي",
    "My Day": "يومي",
    "My KPIs": "مؤشرات أدائي",
    "My Leads": "عملائي",
    "My Performance": "أدائي",
    "My Tasks": "مهامي",
    "My Team": "فريقي",
    "New": "جديد",
    "Next": "التالي",
    "Next action": "الإجراء التالي",
    "No Answer": "لم يرد",
    "No customers to follow up": "لا يوجد عملاء للمتابعة",
    "No matching customers": "لا يوجد عملاء مطابقون",
    "No records": "لا توجد سجلات",
    "No Show": "عدم الحضور",
    "Not Contacted": "لم يتم التواصل",
    "Not Interested": "غير مهتم",
    "Notifications": "الإشعارات",
    "Opportunity": "فرصة بيعية",
    "Opportunities": "الفرص البيعية",
    "Other": "أخرى",
    "Overview": "نظرة عامة",
    "Owner": "المسؤول",
    "Owner attention": "مراجعة التخصيص",
    "Pending Approval": "بانتظار الموافقة",
    "Pending Approvals": "طلبات بانتظار الموافقة",
    "Ownership": "التخصيص",
    "Password": "كلمة المرور",
    "Personal workspace": "مساحة العمل الشخصية",
    "Phone number": "رقم الهاتف",
    "Previous": "السابق",
    "Returning": "عائد",
    "Sales status": "حالة المبيعات",
    "Salesperson": "موظف مبيعات",
    "Save": "حفظ",
    "Scheduled": "مجدول",
    "Search by phone number": "البحث برقم الهاتف",
    "Search customers": "البحث عن العملاء",
    "Settings": "الإعدادات",
    "Shared Inbox": "صندوق الوارد المشترك",
    "Sign in": "تسجيل الدخول",
    "Sign in to Revy AI CRM": "تسجيل الدخول إلى Revy AI CRM",
    "Sign out": "تسجيل الخروج",
    "Skip to main content": "انتقل إلى المحتوى الرئيسي",
    "Sort by": "الترتيب حسب",
    "Source": "المصدر",
    "System": "النظام",
    "Tasks": "المهام",
    "Team": "الفريق",
    "Team Calendar": "تقويم الفريق",
    "Team Leads": "عملاء الفريق",
    "Team pool": "عملاء الفريق غير المسندين",
    "Team Tasks": "مهام الفريق",
    "Team workspace": "مساحة عمل الفريق",
    "Teams": "الفرق",
    "Theme": "المظهر",
    "Toggle navigation": "تبديل قائمة التنقل",
    "Unassigned": "غير مسند",
    "Unclaimed customers": "عملاء غير مسندين",
    "Use your work account to open your workspace.": "استخدم حساب العمل لفتح مساحة العمل.",
    "Username": "اسم المستخدم",
    "Workspace": "مساحة العمل",
    "Workspace sidebar": "الشريط الجانبي لمساحة العمل",
    "Action approval requested": "طلب موافقة على إجراء",
    "Action request approved": "تمت الموافقة على الإجراء",
    "Action request denied": "تم رفض طلب الإجراء",
    "Action type": "نوع الإجراء",
    "Admin override": "تعديل القرار بواسطة مسؤول النظام",
    "All operations": "كل العمليات",
    "All types": "كل الأنواع",
    "Cancellation": "الإلغاء",
    "Changes saved.": "تم حفظ التغييرات.",
    "Completion": "الإكمال",
    "Date": "التاريخ",
    "Edit description": "تعديل الوصف",
    "Enter a note of 1 to 4,000 characters explaining this request or decision.": "أدخل ملاحظة من حرف واحد إلى ٤٠٠٠ حرف لتوضيح الطلب أو القرار.",
    "From date": "من تاريخ",
    "No approval requests": "لا توجد طلبات موافقة",
    "Note for your reviewer": "ملاحظة للمراجع",
    "Original start": "الموعد الأصلي",
    "Overdue": "متأخر",
    "Proposed start": "الموعد المقترح",
    "Record": "تسجيل",
    "Requested operation": "العملية المطلوبة",
    "Reschedule": "إعادة الجدولة",
    "Schedule": "جدولة",
    "Status": "الحالة",
    "Through date": "حتى تاريخ",
    "Today": "اليوم",
    "Type": "النوع",
    "View action": "عرض الإجراء",
    "Access denied": "تم رفض الوصول",
    "Form could not be verified": "تعذر التحقق من النموذج",
    "No notifications": "لا توجد إشعارات",
    "Page not found": "الصفحة غير موجودة",
    "Return to the page and reload it before submitting the form again.": "ارجع إلى الصفحة وأعد تحميلها قبل إرسال النموذج مرة أخرى.",
    "Return to workspace": "العودة إلى مساحة العمل",
    "The page you requested could not be found.": "لم يتم العثور على الصفحة المطلوبة.",
    "View all notifications": "عرض كل الإشعارات",
    "Your account does not have access to this page.": "حسابك لا يملك صلاحية الوصول إلى هذه الصفحة.",
}

CLIENT_ARABIC = {
    "Copied": "تم النسخ",
    "Phone number copied.": "تم نسخ رقم الهاتف.",
    "Copy unavailable": "النسخ غير متاح",
    "Copy unavailable. Select the phone number to copy it.": "النسخ غير متاح. حدّد رقم الهاتف لنسخه.",
    "Notifications, {count} unread": "الإشعارات، {count} غير مقروءة",
    "Notifications": "الإشعارات",
    "Your session ended.": "انتهت جلستك.",
    "Sign in": "تسجيل الدخول",
    "Sign in · Revy AI CRM": "تسجيل الدخول · Revy AI CRM",
    "Return to workspace": "العودة إلى مساحة العمل",
    "This workspace or record is no longer available to your account.": "لم يعد بإمكان حسابك الوصول إلى هذه المساحة أو السجل.",
    "Updates available. Restore or save changes and finish interacting to refresh.": "تتوفر تحديثات. احفظ تغييراتك أو تراجع عنها ثم أنهِ عملك لتحديث الصفحة.",
    "Updates available. Open this view again to refresh.": "تتوفر تحديثات. افتح هذه الصفحة مرة أخرى للاطلاع عليها.",
}


def platform_label(source):
    return {"whatsapp": "WhatsApp", "messenger": "Messenger", "agent": "Unknown platform"}[source]


def current_language():
    return current_user.language if current_user.is_authenticated else session.get("language", "en")


def translate(message):
    if current_language() != "ar":
        return message
    return (ARABIC.get(message) or WORKSPACE_ARABIC.get(message) or VALIDATION_ARABIC.get(message)
            or REPORTING_ARABIC.get(message, message))


def localized_date(value, pattern):
    if current_language() == "ar":
        weekdays = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")
        months = ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس",
                  "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر")
        if hasattr(value, "weekday"):
            pattern = pattern.replace("%a", weekdays[value.weekday()]).replace("%A", weekdays[value.weekday()])
            pattern = pattern.replace("%b", months[value.month - 1]).replace("%B", months[value.month - 1])
    return value.strftime(pattern)


def localized_notification(kind, message):
    if current_language() != "ar":
        return message
    if kind in ("task_assigned", "task_overdue"):
        return message
    if kind == "action_approval":
        operation, separator, rest = message.partition(" · ")
        if separator:
            return f"{translate(operation)}{separator}{rest}"
    if kind in ("assignment", "booking_reminder", "action_overdue", "booking_rescheduled", "booking_cancelled",
                "assigned_ai_booking", "unclaimed_booking"):
        action, separator, date = message.partition(" · ")
        if separator and date.endswith(" Cairo."):
            try:
                time = datetime.strptime(date[:-7], "%d %b %Y, %H:%M")
            except ValueError:
                return message
            return f"{translate(action)} · {localized_date(time, '%d %b %Y, %H:%M')} {translate('Cairo')}."
    return translate(message)


def template_locale():
    language = current_language()
    return {"language": language, "client_locale": CLIENT_ARABIC if language == "ar" else {}}
