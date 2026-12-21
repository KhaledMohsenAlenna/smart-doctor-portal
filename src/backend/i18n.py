"""Bilingual-ready layout: English (LTR) by default, Arabic (RTL) on request.

The language lives in the session (set by /lang/<code>). t() translates the navigation and the
Phase 5 page titles; any text without a translation is shown in English, so nothing breaks.
"""
from flask import has_request_context, session

DEFAULT_LANGUAGE = "en"
LANGUAGES = {"en": "ltr", "ar": "rtl"}
SESSION_LANGUAGE = "ui_lang"

_ARABIC = {
    "My dashboard": "لوحتي",
    "Find a doctor": "ابحث عن طبيب",
    "My appointments": "مواعيدي",
    "My workspace": "مساحة العمل",
    "AI copilot": "المساعد الذكي",
    "Knowledge base": "قاعدة المعرفة",
    "Clinics & doctors": "العيادات والأطباء",
    "Operations": "العمليات",
    "Audit log": "سجل التدقيق",
    "Notifications": "الإشعارات",
    "Log out": "تسجيل الخروج",
    "Log in": "تسجيل الدخول",
    "Register": "إنشاء حساب",
    "Doctor AI copilot": "المساعد الذكي للطبيب",
    "Schedule": "الجدول",
    "Slot management": "إدارة المواعيد المتاحة",
    "Pre-visit brief": "ملخص ما قبل الزيارة",
    "Protocol lookup": "البحث في البروتوكولات",
    "Admin AI operations copilot": "المساعد الذكي لعمليات الإدارة",
    "Multi-clinic operations console": "لوحة عمليات العيادات",
    "Clinic overview": "نظرة عامة على العيادة",
    "Catalog pre-checks": "فحوصات الكتالوج المسبقة",
    "Sudden absence and waitlist": "الغياب المفاجئ وقائمة الانتظار",
    "Patient support queue": "قائمة دعم المرضى",
    "RAG governance": "حوكمة قاعدة المعرفة",
    "Delivery status": "حالة التسليم",
    "Confirm action": "تأكيد الإجراء",
    "Confirm": "تأكيد",
    "Cancel": "إلغاء",
    "Not verified in documents": "غير موثق في المستندات",
    "Not configured": "غير مُعد",
    # assistant workspaces (status, voice, badges)
    "Hello": "أهلًا",
    "Book an appointment": "احجز موعدًا",
    "Upcoming appointments": "المواعيد القادمة",
    "All": "الكل",
    "Booked": "محجوز",
    "No upcoming appointments.": "لا توجد مواعيد قادمة.",
    "Clinic assistant": "مساعد العيادة",
    "New conversation": "محادثة جديدة",
    "Answers come only from the clinic's approved information. It does not give medical advice.":
        "الإجابات من معلومات العيادة المعتمدة فقط، ولا يقدم المساعد نصائح طبية.",
    "Start voice-only mode": "تشغيل وضع الصوت فقط",
    "Show transcript": "إظهار النص",
    "Conversation": "المحادثة",
    "Understood as:": "فُهم على أنه:",
    "Sources:": "المصادر:",
    "Ask about booking, cancelling, opening hours, location or insurance.":
        "اسأل عن الحجز أو الإلغاء أو مواعيد العمل أو العنوان أو التأمين.",
    "A clinic staff member has your request.": "طلبك لدى أحد موظفي العيادة.",
    "Suggested questions": "أسئلة مقترحة",
    "Your question": "سؤالك",
    "Type or dictate your question": "اكتب سؤالك أو أمْلِه صوتيًا",
    "Ask": "اسأل",
    "Talk to a staff member": "تحدث مع أحد الموظفين",
    "What are the clinic opening hours?": "ما هي مواعيد عمل العيادة؟",
    "How can I cancel my appointment?": "إزاي ألغي موعدي؟",
    "Can I reschedule my appointment?": "ممكن أغير ميعاد الحجز؟",
    "Which insurance cards do you accept?": "بتقبلوا أنهي كروت تأمين؟",
    "Where is the clinic located?": "العيادة فين؟",
    "What happens if I arrive late?": "إيه اللي يحصل لو اتأخرت؟",
    "Find a doctor and book": "ابحث عن طبيب واحجز",
    "Open my appointments": "افتح مواعيدي",
    "Cited source": "مصدر موثق",
    "Low confidence · please check": "ثقة منخفضة · يرجى التأكد",
    "Unverified source": "مصدر غير موثق",
    "RBAC Scoped": "صلاحيات محددة",
    "Audit Logged": "مسجل في التدقيق",
    "Confirmation Required": "يتطلب تأكيدًا",
    "Access and audit": "الصلاحيات والتدقيق",
    "System status": "حالة النظام",
    "Only records you are allowed to see are shown; other roles get 403.":
        "تظهر فقط السجلات المسموح لك بها؛ الأدوار الأخرى تحصل على 403.",
    "Every confirmed change is written to the audit log.": "كل تغيير مؤكد يُسجل في سجل التدقيق.",
    "Changes open a review page first; nothing is saved until you confirm.":
        "التغييرات تفتح صفحة مراجعة أولًا؛ لا يُحفظ شيء قبل التأكيد.",
    "Answer providers, tried in order": "مزودو الإجابات بالترتيب",
    "Speech-to-text engines, tried in order": "محركات تحويل الكلام إلى نص بالترتيب",
    "Text-to-speech engines, tried in order": "محركات تحويل النص إلى كلام بالترتيب",
    "Own schedule": "جدولك فقط",
    "Your clinic": "عيادتك",
    "only your own schedule is shown": "يظهر جدولك فقط",
    "Last visit": "آخر زيارة",
    "None with you": "لا توجد معك",
    "Completed": "مكتملة",
    "No-shows": "عدم حضور",
    "Cancelled": "ملغاة",
    "Key figures": "أرقام رئيسية",
    "Occupancy (next 7 days)": "الإشغال (الأيام السبعة القادمة)",
    "slots booked": "مواعيد محجوزة",
    "Cancellations (30 days)": "الإلغاءات (30 يومًا)",
    "No-shows (30 days)": "عدم الحضور (30 يومًا)",
    "Wait-time delta": "فرق وقت الانتظار",
    "Not tracked": "غير متتبع",
    "No check-in times are stored": "لا تُخزن أوقات تسجيل الوصول",
    "Shows the clinics you manage. Every change opens a review page first.":
        "يعرض العيادات التي تديرها. كل تغيير يفتح صفحة مراجعة أولًا.",
    "Drafts come only from your clinic's published documents. A person approves every reply before it is sent.":
        "المسودات من مستندات عيادتك المنشورة فقط، ويوافق موظف على كل رد قبل إرساله.",
    "Open support requests": "طلبات الدعم المفتوحة",
    "Escalations": "التصعيدات",
    "Unanswered questions": "أسئلة بلا إجابة",
    "below": "أقل من",
    "Document flags": "تنبيهات المستندات",
    "stale or conflicting": "قديمة أو متعارضة",
    "Play greeting": "تشغيل الترحيب",
    "Admin-only task": "مهمة للمسؤول فقط",
    # assistant database tools
    "Live clinic data": "بيانات العيادة المباشرة",
    "Needs confirmation": "يحتاج تأكيد",
    "Nothing changes until you confirm on the review page.": "مفيش حاجة هتتغير غير لما تأكد في صفحة المراجعة.",
    "Ask the assistant": "اسأل المساعد",
    "Reads live clinic data for your role. Changes open a review page first.":
        "بيقرا بيانات العيادة المسموحة لدورك. أي تغيير بيفتح صفحة مراجعة الأول.",
    "Staff ticket": "تذكرة الموظفين",
    "is open — you can keep chatting with the assistant.": "مفتوحة — تقدر تكمل كلامك مع المساعد.",
    "See staff replies": "شوف ردود الموظفين",
    "Temporary password for the new account": "باسورد مؤقت للحساب الجديد",
    "Share it with the doctor privately. It is not stored in the chat or shown again.":
        "ابعته للدكتور بشكل خاص. مش بيتخزن في المحادثة ومش هيظهر تاني.",
    # Contact-admin page
    "Contact admin": "تواصل مع الإدارة",
    "Send a request to the clinic admins. It goes to their support queue, and their reply appears on this page.":
        "أرسل طلبًا إلى مسؤولي العيادة. يصل إلى قائمة الدعم لديهم، ويظهر ردهم في هذه الصفحة.",
    "Admins answer requests in the AI operations copilot.": "يرد المسؤولون على الطلبات من مساعد العمليات الذكي.",
    "Open the support queue": "افتح قائمة الدعم",
    "For a medical emergency call 123. Do not send symptoms or medical questions here.":
        "في حالة الطوارئ الطبية اتصل بـ 123. لا ترسل أعراضًا أو أسئلة طبية هنا.",
    "New request": "طلب جديد",
    "Topic": "الموضوع",
    "Choose a topic": "اختر موضوعًا",
    "Appointments": "المواعيد",
    "Account and sign-in": "الحساب وتسجيل الدخول",
    "Technical problem": "مشكلة تقنية",
    "Assistant answer": "إجابة المساعد",
    "Other": "أخرى",
    "Subject": "العنوان",
    "Message": "الرسالة",
    "Send to the admins": "أرسل إلى الإدارة",
    "My requests": "طلباتي",
    "Open": "مفتوح",
    "Assigned": "قيد المتابعة",
    "Resolved": "تم الحل",
    "Contact-admin form": "نموذج التواصل مع الإدارة",
    "Assistant chat": "محادثة المساعد",
    "Staff reply": "رد الموظفين",
    "You have not sent any requests yet.": "لم ترسل أي طلبات بعد.",
    "Request": "الطلب",
    "Patient": "مريض",
    "Doctor": "طبيب",
    "Clinic Admin": "مسؤول العيادة",
    "Choose a topic.": "اختر موضوعًا.",
    "Write a short subject.": "اكتب عنوانًا قصيرًا.",
    "Describe what you need.": "اشرح ما تحتاجه.",
}
_TRANSLATIONS = {"ar": _ARABIC}


def current_language():
    if not has_request_context():
        return DEFAULT_LANGUAGE
    value = session.get(SESSION_LANGUAGE, DEFAULT_LANGUAGE)
    return value if value in LANGUAGES else DEFAULT_LANGUAGE


def text_direction(language=None):
    return LANGUAGES.get(language or current_language(), "ltr")


def translate(text, language=None):
    return _TRANSLATIONS.get(language or current_language(), {}).get(text, text)
