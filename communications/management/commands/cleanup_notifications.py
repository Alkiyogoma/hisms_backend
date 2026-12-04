"""
One-off clean-up of inbox noise left from before the 3 Dec 2026 fixes.

Only UNREAD notifications are touched, so anything someone has already opened
stays. It removes:

  1. Duplicates: the same title, message and link sent to the same person more
     than once. The newest copy is kept.
  2. "Session Expired" notices (no longer sent).
  3. Lesson plan notices held by people who don't head a section (for example
     the Head of School), who no longer receive them.

Runs as a dry run unless --apply is given:

    python manage.py cleanup_notifications           # show what would go
    python manage.py cleanup_notifications --apply   # delete it
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Max

from communications.models import Notification
from users.models import User, UserRole

LESSON_PLAN_TITLES = (
    "New lesson plan submitted",
    "Lesson plan withdrawn",
    "Teacher commented on a lesson plan",
)
SECTION_HOD_ROLES = (UserRole.ECD_HOD, UserRole.PRIMARY_HOD, UserRole.LOWER_SECONDARY_HOD)


class Command(BaseCommand):
    help = "Remove duplicate and no-longer-sent unread notifications (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Delete instead of only reporting.")

    def handle(self, *args, apply=False, **options):
        unread = Notification.objects.filter(is_read=False)

        # 1. Duplicates: keep the newest of each identical group.
        groups = (
            unread.values("recipient_id", "title", "body", "link")
            .annotate(n=Count("id"), keep=Max("id"))
            .filter(n__gt=1)
        )
        duplicate_ids = []
        for g in groups.iterator():
            duplicate_ids.extend(
                unread.filter(
                    recipient_id=g["recipient_id"], title=g["title"], body=g["body"], link=g["link"],
                ).exclude(id=g["keep"]).values_list("id", flat=True)
            )

        # 2. Session expiry notices.
        session_ids = list(unread.filter(title="Session Expired").values_list("id", flat=True))

        # 3. Lesson plan notices for people who don't head a section.
        holders = User.objects.filter(
            notifications__is_read=False, notifications__title__in=LESSON_PLAN_TITLES,
        ).distinct()
        not_hods = [u.pk for u in holders if not u.has_role(*SECTION_HOD_ROLES)]
        lesson_ids = list(
            unread.filter(recipient_id__in=not_hods, title__in=LESSON_PLAN_TITLES).values_list("id", flat=True)
        )

        all_ids = set(duplicate_ids) | set(session_ids) | set(lesson_ids)
        self.stdout.write(
            f"Unread notifications to remove: {len(all_ids)}\n"
            f"  duplicates:                         {len(duplicate_ids)}\n"
            f"  Session Expired:                    {len(session_ids)}\n"
            f"  lesson plan notices, not a section HOD: {len(lesson_ids)}"
        )
        if not apply:
            self.stdout.write(self.style.WARNING("Dry run: nothing deleted. Run again with --apply."))
            return
        with transaction.atomic():
            deleted, _ = Notification.objects.filter(id__in=all_ids).delete()
        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} notifications."))
