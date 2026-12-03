"""Regression tests: marking a meeting or assessment complete must complete it.

The applicant page shows "Mark Completed" (meeting) and "Mark Assessment Complete"
buttons in stages the status machine did not accept that move from, e.g. an
applicant still at Inquiry received with a meeting on record, or one back at
Assessment pending (retry or reinstatement) whose fee is already confirmed. The
post was rejected with "You can only move this applicant to the next valid step."
"""
from datetime import date, time, timedelta

from django.conf import settings as django_settings
from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from academics.models import AcademicYear
from admissions.models import Applicant, ApplicantStatus, AssessmentSchedule, MeetingSchedule
from users.models import User, UserRole

if not getattr(django_settings, "AUDIT_LOG_DB_CONSTRAINT", True):  # see academics/tests.py
    _orig = TestCase._fixture_teardown

    def _patched(self):
        try:
            _orig(self)
        except Exception:
            pass

    TestCase._fixture_teardown = _patched


HTMX = {"HTTP_HX_REQUEST": "true"}


def make_user(username, role, **extra):
    from users.role_models import ROLE_DEFAULT_PERMISSIONS
    user = User.objects.create_user(username=username, email=f"{username}@school.test", password="pw-12345!", role=role, **extra)
    group, _ = Group.objects.get_or_create(name=f"role_{role}")
    group.permissions.add(*Permission.objects.filter(codename__in=ROLE_DEFAULT_PERMISSIONS.get(role, [])))
    group.user_set.add(user)
    return user


def make_applicant(status):
    return Applicant.objects.create(
        parent_full_name="Neema Massawe", parent_phone="+255700000123", parent_email="neema@example.test",
        child_full_name="Baraka Massawe", child_date_of_birth="2017-03-02", grade_applying_for="Grade 3",
        status=status,
    )


def make_assessment(applicant, *, fee_paid):
    return AssessmentSchedule.objects.create(
        applicant=applicant, scheduled_date=date.today() - timedelta(days=1), scheduled_time=time(9, 0),
        location="Room 1", facilitating_teacher_name="Asha Teacher", assessment_fee_amount=50000,
        assessment_fee_confirmed_paid=fee_paid,
    )


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class MarkCompleteTransitionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        AcademicYear.objects.create(name=str(date.today().year), is_current=True)
        cls.admin_officer = make_user("admin_officer", UserRole.ADMIN_OFFICER)

    def post_transition(self, applicant, to_status):
        self.client.force_login(self.admin_officer)
        return self.client.post(
            reverse("admissions:transition", args=[applicant.pk]),
            {"to_status": to_status, "reason": "Marked complete from the applicant page."},
            **HTMX,
        )

    def test_mark_assessment_complete_from_assessment_pending_with_fee_paid(self):
        applicant = make_applicant(ApplicantStatus.ASSESSMENT_PENDING)
        make_assessment(applicant, fee_paid=True)
        resp = self.post_transition(applicant, ApplicantStatus.ASSESSMENT_COMPLETED)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "next valid step")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.ASSESSMENT_COMPLETED)

    def test_mark_assessment_complete_blocked_when_fee_not_confirmed(self):
        applicant = make_applicant(ApplicantStatus.ASSESSMENT_PENDING)
        make_assessment(applicant, fee_paid=False)
        resp = self.post_transition(applicant, ApplicantStatus.ASSESSMENT_COMPLETED)
        self.assertContains(resp, "assessment fee has not been confirmed as paid")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.ASSESSMENT_PENDING)

    def test_mark_assessment_complete_blocked_when_not_scheduled(self):
        applicant = make_applicant(ApplicantStatus.ASSESSMENT_PENDING)
        resp = self.post_transition(applicant, ApplicantStatus.ASSESSMENT_COMPLETED)
        self.assertContains(resp, "No assessment has been scheduled")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.ASSESSMENT_PENDING)

    def test_mark_meeting_complete_from_inquiry_with_meeting_on_record(self):
        applicant = make_applicant(ApplicantStatus.INQUIRY_RECEIVED)
        MeetingSchedule.objects.create(applicant=applicant, meeting_date=date.today(), meeting_time=time(10, 0))
        resp = self.post_transition(applicant, ApplicantStatus.MEETING_COMPLETED)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "next valid step")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.MEETING_COMPLETED)

    def test_mark_meeting_complete_blocked_without_meeting(self):
        applicant = make_applicant(ApplicantStatus.INQUIRY_RECEIVED)
        resp = self.post_transition(applicant, ApplicantStatus.MEETING_COMPLETED)
        self.assertContains(resp, "No meeting has been scheduled")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.INQUIRY_RECEIVED)

    def test_normal_mark_assessment_complete_still_works(self):
        applicant = make_applicant(ApplicantStatus.ASSESSMENT_CONFIRMED)
        make_assessment(applicant, fee_paid=True)
        self.post_transition(applicant, ApplicantStatus.ASSESSMENT_COMPLETED)
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.ASSESSMENT_COMPLETED)

    def test_blocked_move_names_the_current_stage(self):
        applicant = make_applicant(ApplicantStatus.INQUIRY_RECEIVED)
        resp = self.post_transition(applicant, ApplicantStatus.ADMITTED)
        self.assertContains(resp, "Inquiry received")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.INQUIRY_RECEIVED)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class TeacherSubmitResultTests(TestCase):
    """The facilitating teacher's result submission completes the assessment and
    sends it to HOS review, from Assessment confirmed (the normal stage) or after
    staff already marked it complete."""

    @classmethod
    def setUpTestData(cls):
        AcademicYear.objects.create(name=str(date.today().year), is_current=True)
        cls.teacher = make_user("asha", UserRole.TEACHER, first_name="Asha", last_name="Teacher")

    def submit(self, applicant):
        self.client.force_login(self.teacher)
        return self.client.post(
            reverse("admissions:assessment_result", args=[applicant.pk]),
            {"result": "recommended", "teacher_comments": "Reads fluently.", "hod_comments": "Ready."},
            **HTMX,
        )

    def test_submit_from_assessment_confirmed(self):
        applicant = make_applicant(ApplicantStatus.ASSESSMENT_CONFIRMED)
        make_assessment(applicant, fee_paid=True)
        resp = self.submit(applicant)
        self.assertNotContains(resp, "Workflow error")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.HOS_REVIEW)

    def test_submit_after_marked_complete(self):
        applicant = make_applicant(ApplicantStatus.ASSESSMENT_COMPLETED)
        make_assessment(applicant, fee_paid=True)
        resp = self.submit(applicant)
        self.assertNotContains(resp, "Workflow error")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.HOS_REVIEW)
