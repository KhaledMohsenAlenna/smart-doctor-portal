"""Wording of every e-mail / SMS / WhatsApp message, in English and Egyptian Arabic.

render(kind, language, **context) -> (subject, body). Bodies are plain text, short enough to read on a phone, and
never contain medical details: only who, where and when, plus a link back to the portal.
"""

TEMPLATES = {
    "VERIFY_EMAIL": {
        "en": ("Confirm your ClinicCare e-mail",
               "Hello {name},\n\nConfirm your e-mail to start booking appointments:\n{link}\n\n"
               "The link works for {hours} hours. If you did not create an account, ignore this message."),
        "ar": ("أكّد إيميلك في ClinicCare",
               "أهلاً {name}،\n\nأكّد إيميلك عشان تقدر تحجز مواعيد:\n{link}\n\n"
               "اللينك شغال لمدة {hours} ساعة. لو إنت ماعملتش حساب، تجاهل الرسالة دي."),
    },
    "RESET_PASSWORD": {
        "en": ("Reset your ClinicCare password",
               "Hello {name},\n\nUse this link to choose a new password:\n{link}\n\n"
               "The link works once, for {minutes} minutes. If you did not ask for it, ignore this message: "
               "your password stays the same."),
        "ar": ("تغيير كلمة السر في ClinicCare",
               "أهلاً {name}،\n\nاستخدم اللينك ده عشان تختار كلمة سر جديدة:\n{link}\n\n"
               "اللينك يشتغل مرة واحدة لمدة {minutes} دقيقة. لو إنت ماطلبتش ده، تجاهل الرسالة وكلمة السر مش هتتغير."),
    },
    "BOOKED": {
        "en": ("Appointment confirmed: {date} {time}",
               "Your appointment with {doctor} at {clinic} is booked for {date} at {time} ({timezone}).\n"
               "Manage it: {link}"),
        "ar": ("تم تأكيد ميعادك: {date} {time}",
               "ميعادك مع {doctor} في {clinic} اتحجز يوم {date} الساعة {time} ({timezone}).\nتقدر تتابعه من هنا: {link}"),
    },
    "CANCELLED": {
        "en": ("Appointment cancelled: {date} {time}",
               "Your appointment with {doctor} at {clinic} on {date} at {time} was cancelled.\nBook again: {link}"),
        "ar": ("تم إلغاء ميعادك: {date} {time}",
               "ميعادك مع {doctor} في {clinic} يوم {date} الساعة {time} اتلغى.\nتقدر تحجز تاني: {link}"),
    },
    "RESCHEDULED": {
        "en": ("Appointment moved to {date} {time}",
               "Your appointment with {doctor} at {clinic} is now on {date} at {time} ({timezone}).\n"
               "Manage it: {link}"),
        "ar": ("ميعادك اتنقل لـ {date} {time}",
               "ميعادك مع {doctor} في {clinic} بقى يوم {date} الساعة {time} ({timezone}).\nتقدر تتابعه من هنا: {link}"),
    },
    "REMINDER": {
        "en": ("Reminder: {doctor} tomorrow at {time}",
               "Reminder: you see {doctor} at {clinic} on {date} at {time} ({timezone}). "
               "Can't come? Cancel or reschedule so another patient can use the time: {link}"),
        "ar": ("تذكير: ميعادك مع {doctor} الساعة {time}",
               "تذكير: عندك ميعاد مع {doctor} في {clinic} يوم {date} الساعة {time} ({timezone}). "
               "مش هتقدر تيجي؟ الغي أو أجّل عشان مريض تاني يستفيد بالميعاد: {link}"),
    },
    "SCHEDULE_CHANGED": {
        "en": ("Action needed: your appointment on {date}",
               "{doctor} is no longer available on {date} at {time} at {clinic}. Your appointment is NOT cancelled "
               "yet: please choose a new time or cancel here: {link}\nThe clinic team will also contact you."),
        "ar": ("مطلوب منك: ميعادك يوم {date}",
               "{doctor} مش هيكون متاح يوم {date} الساعة {time} في {clinic}. ميعادك لسه ما اتلغاش: "
               "اختار ميعاد جديد أو الغيه من هنا: {link}\nوفريق العيادة هيتواصل معاك كمان."),
    },
    "WAITLIST_OFFER": {
        "en": ("A time opened with {doctor}: {date} {time}",
               "Good news: {doctor} at {clinic} has a free time on {date} at {time} ({timezone}). "
               "It is held for you until {hold_until}. Book it: {link}"),
        "ar": ("في ميعاد فاضي مع {doctor}: {date} {time}",
               "خبر حلو: {doctor} في {clinic} عنده ميعاد فاضي يوم {date} الساعة {time} ({timezone}). "
               "محجوز ليك لحد {hold_until}. احجزه من هنا: {link}"),
    },
}


class _Defaults(dict):
    def __missing__(self, key):
        return ""


def render(kind, language="en", **context):
    variants = TEMPLATES[kind]
    subject, body = variants.get(language) or variants["en"]
    values = _Defaults(context)
    return subject.format_map(values), body.format_map(values)


REPLY_HINTS = {
    "REMINDER": {"en": "Reply 1 to confirm or 2 to cancel.", "ar": "رد بـ 1 للتأكيد أو 2 للإلغاء."},
    "WAITLIST_OFFER": {"en": "Reply 1 to book it or 2 to pass it on.", "ar": "رد بـ 1 للحجز أو 2 لتركه لغيرك."},
}

OTP = {
    "en": "ClinicCare code: {code}. Valid {minutes} min. Never share it.",
    "ar": "رمز ClinicCare: {code}. صالح {minutes} دقائق. لا تشاركه.",
}


def short_text(kind, language="en", reply_hint=False, hint_first=False, **context):
    """SMS / WhatsApp version: the body on one line (the sender caps SMS length). reply_hint adds the
    "reply 1 / 2" instruction when the message opens a prompt (services/messaging.py); hint_first puts it at the
    start so a one-segment SMS never loses it to truncation."""
    text = " ".join(render(kind, language, **context)[1].split())
    if reply_hint and kind in REPLY_HINTS:
        hint = REPLY_HINTS[kind].get(language) or REPLY_HINTS[kind]["en"]
        text = f"{hint} {text}" if hint_first else f"{text} {hint}"
    return text


def otp_text(language, code, minutes):
    return (OTP.get(language) or OTP["en"]).format(code=code, minutes=minutes)
