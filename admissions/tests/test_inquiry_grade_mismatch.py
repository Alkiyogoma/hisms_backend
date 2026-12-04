"""Regression tests: an inquiry grade that isn't one of the school's class names.

The website inquiry form offered a hard-coded list ("Pre-KG", "Preschool", ...)
that didn't match the GradeClass names ("Pre-Kindergarten", "Pre-School", ...).
Every later status change ran Applicant.full_clean(), so "Mark Completed" failed
with "__all__: Selected grade is not active. Please choose a valid grade from dropdown."
"""
import json
from datetime import date, time
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from academics.models import AcademicYear, Department, GradeClass
from admissions.models import Applicant, ApplicantStatus, MeetingSchedule
from admissions.tests.test_mark_complete import HTMX, make_user
from users.models import UserRole


class _InlineThread:
    def __init__(self, target=None, **kwargs):
        self.target = target

    def start(self):
        self.target()


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class GradeMismatchStatusChangeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        AcademicYear.objects.create(name=str(date.today().year), is_current=True)
        GradeClass.objects.create(name="Pre-Kindergarten", department=Department.ECD)
        cls.admin_officer = make_user("admin_officer", UserRole.ADMIN_OFFICER)

    def test_mark_meeting_complete_with_unmatched_grade(self):
        applicant = Applicant.objects.create(
            parent_full_name="Anna Mwasha", parent_phone="+255700000124", child_full_name="Ian George",
            child_date_of_birth="2024-12-31", grade_applying_for="Pre-KG",
            status=ApplicantStatus.INQUIRY_RECEIVED,
        )
        MeetingSchedule.objects.create(applicant=applicant, meeting_date=date.today(), meeting_time=time(12, 0))
        self.client.force_login(self.admin_officer)
        resp = self.client.post(
            reverse("admissions:transition", args=[applicant.pk]),
            {"to_status": ApplicantStatus.MEETING_COMPLETED, "reason": "Meeting completed successfully."},
            **HTMX,
        )
        self.assertNotContains(resp, "Selected grade is not active")
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.MEETING_COMPLETED)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", SITE_URL="https://school.test")
class ParentInquiryGradeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        GradeClass.objects.create(name="Pre-Kindergarten", department=Department.ECD, sort_order=1)
        GradeClass.objects.create(name="Grade 1", department=Department.PRIMARY, sort_order=4)

    def submit(self, grade):
        data = {
            "child": {"name": "Ian George", "grade": grade},
            "parent": {"name": "Anna Mwasha", "phone": "+255700000124"},
            "appointment": {},
        }
        with patch("threading.Thread", _InlineThread):
            return self.client.post(reverse("admissions:parent_inquiry"),
                                    {"action": "parent_submit", "data": json.dumps(data)})

    def test_form_offers_the_school_class_names(self):
        resp = self.client.get(reverse("admissions:parent_inquiry"))
        self.assertEqual(resp.context["grade_options"], ["Pre-Kindergarten", "Grade 1"])
        self.assertNotContains(resp, "Pre-KG")

    def test_grade_is_stored_as_the_class_name(self):
        resp = self.submit("pre-kindergarten")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Applicant.objects.get().grade_applying_for, "Pre-Kindergarten")

    def test_unknown_grade_is_rejected(self):
        resp = self.submit("Pre-KG")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("from the list", resp.json()["error"])
        self.assertFalse(Applicant.objects.exists())


class ParentPortalAdmissionFormGradeTests(TestCase):
    """The portal admission form used to fall back to a hard-coded "Pre-KG" list."""

    def test_portal_form_offers_the_school_class_names(self):
        GradeClass.objects.create(name="Pre-Kindergarten", department=Department.ECD, sort_order=1)
        GradeClass.objects.create(name="Grade 1", department=Department.PRIMARY, sort_order=4)
        parent = make_user("anna", UserRole.PARENT)
        Applicant.objects.create(
            parent_full_name="Anna Mwasha", parent_phone="+255700000124", parent_email=parent.email,
            child_full_name="Ian George", grade_applying_for="Pre-Kindergarten", status=ApplicantStatus.ADMITTED,
        )
        self.client.force_login(parent)
        resp = self.client.get(reverse("parent_portal:admission_form"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.context["grade_options_json"]), ["Pre-Kindergarten", "Grade 1"])
        self.assertNotContains(resp, "['Pre-KG','Kindergarten'")  # the old hard-coded option list

    def test_ecd_class_names_get_ecd_tuition(self):
        from admissions.fees import TUITION_ECD, fee_schedule, tuition_for
        GradeClass.objects.create(name="Pre-Kindergarten", department=Department.ECD)
        GradeClass.objects.create(name="ABC Class", department=Department.ECD)
        schedule = fee_schedule()
        for grade in ("Pre-Kindergarten", "ABC Class", "Pre-KG"):
            self.assertEqual(tuition_for(grade, schedule), TUITION_ECD, grade)


class FixInquiryGradesCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        GradeClass.objects.create(name="Pre-Kindergarten", department=Department.ECD)
        GradeClass.objects.create(name="Pre-School", department=Department.ECD)
        GradeClass.objects.create(name="Grade 1", department=Department.PRIMARY)

    def make(self, grade, status=ApplicantStatus.INQUIRY_RECEIVED):
        return Applicant.objects.create(
            parent_full_name="Anna Mwasha", parent_phone="+255700000124", child_full_name=f"Child {grade}",
            grade_applying_for=grade, status=status,
        )

    def run_command(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command("fix_inquiry_grades", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_lists_without_saving(self):
        a = self.make("Pre-KG")
        out = self.run_command()
        self.assertIn('"Pre-KG" -> "Pre-Kindergarten"', out)
        a.refresh_from_db()
        self.assertEqual(a.grade_applying_for, "Pre-KG")

    def test_apply_fixes_aliases_and_case_and_lists_unmatched(self):
        prekg, preschool, lower, ok, abc = (self.make(g) for g in ("Pre-KG", "Preschool", "grade 1", "Grade 1", "ABC"))
        enrolled = self.make("Pre-KG", status=ApplicantStatus.ENROLLED)
        out = self.run_command("--apply")
        for obj, expected in ((prekg, "Pre-Kindergarten"), (preschool, "Pre-School"), (lower, "Grade 1"),
                              (ok, "Grade 1"), (abc, "ABC"), (enrolled, "Pre-KG")):
            obj.refresh_from_db()
            self.assertEqual(obj.grade_applying_for, expected)
        self.assertIn('No match for', out)
        self.assertIn('"ABC"', out)
        self.assertIn("3 fixed, 1 with no match.", out)

    def test_map_option(self):
        abc = self.make("ABC")
        self.run_command("--apply", "--map", "ABC=Pre-School")
        abc.refresh_from_db()
        self.assertEqual(abc.grade_applying_for, "Pre-School")

    def test_map_to_unknown_class_is_refused(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.run_command("--map", "ABC=Nursery")
