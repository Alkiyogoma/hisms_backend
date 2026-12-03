from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone
from datetime import timedelta
from events.models import CalendarEvent
from communications.email_service import dispatch_notification
from users.models import User, UserRole

REMINDER_PREFIX = "Event Reminder: "


def reminder_title(event):
    return f"{REMINDER_PREFIX}{event.title}"


class Command(BaseCommand):
    help = "Send event reminders 2 days before, and remove reminders for events that are over"

    def handle(self, *args, **options):
        today = timezone.localdate()
        removed = self.remove_past_reminders(today)

        events = CalendarEvent.objects.filter(
            start_date=today + timedelta(days=2),
            is_published=True,
            is_archived=False,
            reminder_sent=False
        )

        count = 0
        for event in events:
            # Claim the event first, so two overlapping runs can't both send.
            if not CalendarEvent.objects.filter(pk=event.pk, reminder_sent=False).update(reminder_sent=True):
                continue

            # FR-CAL-006/007: Target audience  build queryset correctly
            if event.notify_parents and event.notify_staff:
                users = User.objects.filter(is_active=True)
            elif event.notify_parents:
                users = User.objects.filter(is_active=True, role=UserRole.PARENT)
            elif event.notify_staff:
                users = User.objects.filter(is_active=True).exclude(role=UserRole.PARENT)
            else:
                users = User.objects.none()

            msg = f"Reminder: {event.title} is happening in 2 days on {event.start_date}. {event.description[:100]}"

            for user in users.distinct():
                dispatch_notification(
                    user=user,
                    title=reminder_title(event),
                    message=msg,
                    link="/events/",
                    actor=None
                )
            count += 1

        self.stdout.write(self.style.SUCCESS(
            f"Sent reminders for {count} events. Removed {removed} reminders for past events."
        ))

    def remove_past_reminders(self, today):
        """Delete inbox reminders for events that have finished, so nobody is
        reminded of something that already happened."""
        from communications.models import Notification

        past = CalendarEvent.objects.filter(reminder_sent=True).filter(
            Q(end_date__lt=today) | Q(end_date__isnull=True, start_date__lt=today)
        )
        removed = 0
        for event in past:
            deleted, _ = Notification.objects.filter(
                title=reminder_title(event),
                body__contains=f" on {event.start_date}.",
            ).delete()
            removed += deleted
        return removed
