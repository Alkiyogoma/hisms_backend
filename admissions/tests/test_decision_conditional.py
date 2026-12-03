"""Regression tests: choosing Conditional on the HOS decision card.

ApplicantDecisionView passed conditions= to transition_applicant_status, which
takes no such argument, so a conditional admission crashed with a TypeError (500).
"""
from datetime import date

from django.test import TestCase, override_settings
from django.urls import reverse

from academics.models import AcademicYear
from admissions.models import ApplicantStatus
from admissions.tests.test_mark_complete import HTMX, make_applicant, make_user
from users.models import UserRole


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ConditionalDecisionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        AcademicYear.objects.create(name=str(date.today().year), is_current=True)
        cls.hos = make_user("hos", UserRole.HEAD_OF_SCHOOL)

    def decide(self, applicant, data):
        self.client.force_login(self.hos)
        return self.client.post(reverse("admissions:decision", args=[applicant.pk]), data, **HTMX)

    def test_conditional_decision_saves_conditions(self):
        applicant = make_applicant(ApplicantStatus.HOS_DECISION)
        resp = self.decide(applicant, {
            "to_status": ApplicantStatus.CONDITIONAL,
            "reason": "Strong interview.",
            "conditions": "Attend reading support for one term.",
        })
        self.assertEqual(resp.status_code, 200)
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.CONDITIONAL)
        self.assertEqual(applicant.conditional_conditions, "Attend reading support for one term.")

    def test_conditional_decision_requires_conditions(self):
        applicant = make_applicant(ApplicantStatus.HOS_DECISION)
        resp = self.decide(applicant, {"to_status": ApplicantStatus.CONDITIONAL, "conditions": "  "})
        self.assertEqual(resp.status_code, 200)
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.HOS_DECISION)
        msgs = [str(m) for m in resp.context["messages"]] if resp.context else []
        self.assertIn("Enter the conditions for this conditional admission.", msgs)

    def test_admit_decision_still_works(self):
        applicant = make_applicant(ApplicantStatus.HOS_DECISION)
        self.decide(applicant, {"to_status": ApplicantStatus.ADMITTED})
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, ApplicantStatus.ADMITTED)
