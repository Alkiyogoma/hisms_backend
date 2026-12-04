"""
Issue log, 2 Dec 2026: notifications going to the wrong people, repeating,
outliving their event or carrying no information.
"""
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

import academics.tests  # noqa: F401  (applies the SQLite teardown shim)
from academics.models import (
    AcademicYear, Department, GradeClass, LessonPlan, LessonPlanStatus,
    ReportCard, ReportCardStatus, Term,
)
from communications.models import Notification
from events.models import CalendarEvent
from students.models import Student, StudentStatus
from tasks.models import Task
from users.models import User, UserRole


def make_user(username, role, **extra):
    return User.objects.create_user(
        username=username, email=f"{username}@example.test", password="x", role=role,
        first_name=username.title(), last_name="Test", **extra,
    )


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NotificationNoiseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        today = timezone.localdate()
        year = AcademicYear.objects.create(name="2026/2027", is_current=True)
        cls.term = Term.objects.create(
            academic_year=year, name="Term 1",
            start_date=today - timedelta(days=90), end_date=today + timedelta(days=30),
        )
        GradeClass.objects.create(name="Grade 5", department=Department.PRIMARY)
        GradeClass.objects.create(name="Grade 8", department=Department.LOWER_SECONDARY)
        GradeClass.objects.create(name="Pre-School", department=Department.ECD)

        cls.teacher = make_user("teacher", UserRole.TEACHER)
        cls.primary_hod = make_user("primaryhod", UserRole.PRIMARY_HOD)
        cls.ls_hod = make_user("lshod", UserRole.LOWER_SECONDARY_HOD)
        cls.ecd_hod = make_user("ecdhod", UserRole.ECD_HOD)
        cls.hos = make_user("hos", UserRole.HEAD_OF_SCHOOL)

    def plan(self, class_name="Grade 5", subject="Mathematics", week_start=None, **kw):
        week_start = week_start or timezone.localdate() - timedelta(days=timezone.localdate().weekday())
        return LessonPlan.objects.create(
            teacher=self.teacher, term=self.term, class_name=class_name, subject_name=subject,
            week_start_date=week_start, day_of_week="tue", lesson_title="Fractions",
            status=LessonPlanStatus.SUBMITTED, **kw,
        )

    def inbox(self, user, title=None):
        qs = Notification.objects.filter(recipient=user)
        return qs.filter(title=title) if title else qs

    # ── Lesson plan submissions ───────────────────────────────────────
    def test_submission_goes_to_section_hod_only_in_app(self):
        from academics.views.lesson_plans import _notify_hod_lesson_plan
        _notify_hod_lesson_plan(self.plan(), self.teacher)

        self.assertEqual(self.inbox(self.primary_hod, "New lesson plan submitted").count(), 1)
        for other in (self.hos, self.ls_hod, self.ecd_hod, self.teacher):
            self.assertFalse(self.inbox(other).exists(), other.username)
        self.assertEqual(len(mail.outbox), 0)
        body = self.inbox(self.primary_hod).get().body
        self.assertIn("Fractions", body)
        self.assertIn("week of", body)

    def test_hod_with_extra_section_role_is_notified(self):
        from academics.views.lesson_plans import _notify_hod_lesson_plan
        from users.role_models import RoleConfig
        dual = make_user("dual", UserRole.TEACHER)
        rc, _ = RoleConfig.objects.get_or_create(role=UserRole.LOWER_SECONDARY_HOD)
        dual.extra_roles.add(rc)
        _notify_hod_lesson_plan(self.plan(class_name="Grade 8"), self.teacher)
        self.assertTrue(self.inbox(dual, "New lesson plan submitted").exists())
        self.assertTrue(self.inbox(self.ls_hod, "New lesson plan submitted").exists())

    def test_resubmitting_before_hod_reads_sends_one_notice(self):
        from academics.views.lesson_plans import _notify_hod_lesson_plan
        plan = self.plan()
        _notify_hod_lesson_plan(plan, self.teacher)
        _notify_hod_lesson_plan(plan, self.teacher)
        self.assertEqual(self.inbox(self.primary_hod, "New lesson plan submitted").count(), 1)

        self.inbox(self.primary_hod).update(is_read=True)
        _notify_hod_lesson_plan(plan, self.teacher)
        self.assertEqual(self.inbox(self.primary_hod, "New lesson plan submitted").count(), 2)

    # ── Lesson plan review tasks ──────────────────────────────────────
    def test_lower_secondary_review_task_goes_to_lower_secondary_hod(self):
        from tasks.services import generate_lesson_plan_review_tasks
        generate_lesson_plan_review_tasks(self.plan(class_name="Grade 8"))
        self.assertTrue(Task.objects.filter(assigned_to=self.ls_hod).exists())
        self.assertFalse(Task.objects.filter(assigned_to=self.ecd_hod).exists())

    def test_late_plan_task_is_not_already_overdue_and_sends_no_second_notice(self):
        from tasks.services import generate_lesson_plan_review_tasks
        old_week = timezone.localdate() - timedelta(days=60)
        old_week -= timedelta(days=old_week.weekday())
        generate_lesson_plan_review_tasks(self.plan(week_start=old_week))
        task = Task.objects.get(assigned_to=self.primary_hod)
        self.assertGreater(task.due_date, timezone.now())
        self.assertFalse(task.is_overdue)
        self.assertFalse(self.inbox(self.primary_hod).filter(title__startswith="New Task").exists())

    # ── ECD evaluations ───────────────────────────────────────────────
    def test_ecd_reviewers_exclude_submitter_and_hos(self):
        from academics.utils import section_hods_for_class
        other_ecd_hod = make_user("ecdhod2", UserRole.ECD_HOD)
        hods = set(section_hods_for_class("Pre-School", exclude=self.ecd_hod))
        self.assertEqual(hods, {other_ecd_hod})

    # ── Reports returned / signed off ─────────────────────────────────
    def report(self, **kw):
        student = Student.objects.create(
            admission_no=f"S-{ReportCard.objects.count()}", first_name="Uriel", last_name="Test",
            class_name="Grade 5", status=StudentStatus.ACTIVE,
        )
        return ReportCard.objects.create(student=student, term=self.term, generated_by=self.teacher, **kw)

    def test_return_for_edit_requires_reason(self):
        from academics.services import reject_report_for_edit
        rc = self.report(status=ReportCardStatus.PENDING_SIGN_OFF)
        for blank in ("", "   "):
            with self.assertRaises(ValidationError):
                reject_report_for_edit(rc, self.hos, reason=blank)
        rc.refresh_from_db()
        self.assertEqual(rc.status, ReportCardStatus.PENDING_SIGN_OFF)
        self.assertFalse(self.inbox(self.teacher).exists())

        reject_report_for_edit(rc, self.hos, reason="Fix the Maths comment")
        notice = self.inbox(self.teacher, "Report Returned for Edit").get()
        self.assertIn("Reason: Fix the Maths comment", notice.body)

    # ── Session expiry ────────────────────────────────────────────────
    def test_session_expiry_creates_no_notification(self):
        self.client.force_login(self.teacher)
        session = self.client.session
        session["_last_activity"] = timezone.now().timestamp() - 10 ** 6
        session.save()
        self.client.get("/")
        self.assertFalse(self.inbox(self.teacher, "Session Expired").exists())

    # ── Event reminders ───────────────────────────────────────────────
    def run_reminders(self):
        call_command("send_event_reminders", stdout=StringIO())

    def test_reminder_sent_once_and_removed_after_event(self):
        today = timezone.localdate()
        event = CalendarEvent.objects.create(
            title="Parent-Teacher Conference", start_date=today + timedelta(days=2),
            notify_parents=False, notify_staff=True,
        )
        self.run_reminders()
        self.run_reminders()
        title = "Event Reminder: Parent-Teacher Conference"
        self.assertEqual(self.inbox(self.teacher, title).count(), 1)

        # Three days later the conference is over: the reminder goes.
        with mock.patch("django.utils.timezone.localdate", return_value=today + timedelta(days=3)):
            self.run_reminders()
        self.assertFalse(Notification.objects.filter(title=title).exists())
        event.refresh_from_db()
        self.assertTrue(event.reminder_sent)

    def test_reminder_kept_while_multi_day_event_is_running(self):
        today = timezone.localdate()
        CalendarEvent.objects.create(
            title="End-Term Exams", start_date=today + timedelta(days=2),
            end_date=today + timedelta(days=10), notify_parents=False, notify_staff=True,
        )
        self.run_reminders()
        with mock.patch("django.utils.timezone.localdate", return_value=today + timedelta(days=5)):
            self.run_reminders()
        self.assertTrue(self.inbox(self.teacher, "Event Reminder: End-Term Exams").exists())

    # ── Unconfirmed attendance ────────────────────────────────────────
    def test_admin_officer_gets_one_notice_per_class_with_link(self):
        ao = make_user("adminofficer", UserRole.ADMIN_OFFICER)
        for i, cls in enumerate(["Grade 5", "Grade 5", "Grade 8"]):
            Student.objects.create(
                admission_no=f"A-{i}", first_name=f"Kid{i}", last_name="Test",
                class_name=cls, status=StudentStatus.ACTIVE,
            )
        call_command("check_unconfirmed_attendance", stdout=StringIO())
        notices = self.inbox(ao).order_by("title")
        self.assertEqual(
            [n.title for n in notices],
            ["Unconfirmed Attendance - Grade 5 (2)", "Unconfirmed Attendance - Grade 8 (1)"],
        )
        self.assertEqual(notices[0].link, "/attendance/?class_name=Grade+5")
        self.assertFalse([m for m in mail.outbox if ao.email in m.to])

    # ── Duplicates at send time ───────────────────────────────────────
    def test_identical_notice_moments_apart_is_sent_once(self):
        from communications.email_service import dispatch_notification
        for _ in range(3):  # e.g. a double-clicked "Return" button
            dispatch_notification(self.teacher, "Report Returned for Edit", "Reason: fix", link="/x/")
        self.assertEqual(self.inbox(self.teacher, "Report Returned for Edit").count(), 1)
        self.assertEqual(len(mail.outbox), 1)

        # Once read, or once the window has passed, a new one is sent.
        self.inbox(self.teacher).update(is_read=True)
        dispatch_notification(self.teacher, "Report Returned for Edit", "Reason: fix", link="/x/")
        self.assertEqual(self.inbox(self.teacher, "Report Returned for Edit").count(), 2)

    # ── Clean-up of old noise ─────────────────────────────────────────
    def test_cleanup_command_removes_old_noise_only_with_apply(self):
        mk = lambda user, title, body="b", **kw: Notification.objects.create(
            recipient=user, title=title, body=body, **kw)
        dupes = [mk(self.primary_hod, "New lesson plan submitted", "Jeremiah, Grade 5") for _ in range(3)]
        mk(self.primary_hod, "New lesson plan submitted", "Other teacher")
        mk(self.hos, "New lesson plan submitted", "Jeremiah, Grade 5")
        mk(self.teacher, "Session Expired")
        mk(self.teacher, "Report Signed Off", is_read=True)
        mk(self.teacher, "Report Signed Off", is_read=True)
        before = Notification.objects.count()

        call_command("cleanup_notifications", stdout=StringIO())
        self.assertEqual(Notification.objects.count(), before)  # dry run

        call_command("cleanup_notifications", "--apply", stdout=StringIO())
        self.assertEqual(
            list(self.inbox(self.primary_hod).order_by("id").values_list("id", flat=True)),
            [dupes[-1].id, dupes[-1].id + 1],
        )
        self.assertFalse(self.inbox(self.hos).exists())
        self.assertFalse(self.inbox(self.teacher, "Session Expired").exists())
        self.assertEqual(self.inbox(self.teacher, "Report Signed Off").count(), 2)  # read: kept
