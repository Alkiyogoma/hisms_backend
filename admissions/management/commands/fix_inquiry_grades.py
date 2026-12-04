"""List (and optionally fix) applicants whose grade isn't one of the school's classes.

Inquiries from the old website form stored grades like "Pre-KG" or "Preschool"
that don't match a GradeClass name ("Pre-Kindergarten", "Pre-School"). Staff
then see an empty grade in Edit Inquiry, and enrolment can't place the student.

    python manage.py fix_inquiry_grades                     # dry run: list them
    python manage.py fix_inquiry_grades --apply             # fix the confident matches
    python manage.py fix_inquiry_grades --map "ABC=Pre-School" --apply

A grade is matched to a class when, ignoring case, spaces and punctuation, it
equals the class name or a known old website name for it. --map adds or
overrides a mapping; its target must be an existing class. Anything left
unmatched is listed so staff can fix it in Edit Inquiry.
"""
import re

from django.core.management.base import BaseCommand, CommandError

from academics.models import GradeClass
from admissions.models import Applicant, ApplicantStatus

# Old website-form names -> the class name they meant.
KNOWN_ALIASES = {
    "Pre-KG": "Pre-Kindergarten",
    "PreKG": "Pre-Kindergarten",
    "Preschool": "Pre-School",
    "KG": "Kindergarten",
}

# Finished applications are left alone.
SKIP_STATUSES = {ApplicantStatus.ENROLLED, ApplicantStatus.WITHDRAWN, ApplicantStatus.DENIED}


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


class Command(BaseCommand):
    help = "List applicants whose grade doesn't match a class name, and fix the confident matches with --apply."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the fixes (default is a dry run).")
        parser.add_argument(
            "--map", action="append", default=[], metavar="OLD=CLASS",
            help='Extra mapping, e.g. --map "ABC=Pre-School". Can be repeated.',
        )
        parser.add_argument("--include-closed", action="store_true",
                            help="Also check enrolled, withdrawn and denied applicants.")

    def handle(self, *args, **opts):
        classes = list(GradeClass.objects.values_list("name", flat=True))
        if not classes:
            raise CommandError("No classes are set up, so there is nothing to match grades against.")
        by_key = {_key(name): name for name in classes}

        mapping = {}  # normalised old grade -> class name
        for old, target in KNOWN_ALIASES.items():
            if _key(target) in by_key:
                mapping[_key(old)] = by_key[_key(target)]
        for item in opts["map"]:
            if "=" not in item:
                raise CommandError(f'--map "{item}" must look like OLD=CLASS.')
            old, target = (part.strip() for part in item.split("=", 1))
            if _key(target) not in by_key:
                raise CommandError(f'--map "{item}": there is no class called "{target}". Classes: {", ".join(sorted(classes))}.')
            mapping[_key(old)] = by_key[_key(target)]

        applicants = Applicant.objects.order_by("pk")
        if not opts["include_closed"]:
            applicants = applicants.exclude(status__in=SKIP_STATUSES)

        fixable, unmatched = [], []
        for applicant in applicants.only("pk", "reference_number", "child_full_name", "grade_applying_for", "status"):
            grade = (applicant.grade_applying_for or "").strip()
            if grade in classes:
                continue
            target = by_key.get(_key(grade)) or mapping.get(_key(grade))
            (fixable if target else unmatched).append((applicant, grade, target))

        apply = opts["apply"]
        for applicant, grade, target in fixable:
            verb = "Fixed" if apply else "Would fix"
            self.stdout.write(f"{verb} {applicant.reference_number or applicant.pk} {applicant.child_full_name}: "
                              f'"{grade}" -> "{target}"')
            if apply:
                applicant.grade_applying_for = target
                applicant.save(update_fields=["grade_applying_for", "updated_at"])
                from audit.models import log_event
                log_event(
                    actor=None, action_type="ADMISSION_GRADE_FIXED", model_name="Applicant",
                    object_id=applicant.pk,
                    description=f"Grade for {applicant.child_full_name} changed from '{grade}' to '{target}' (fix_inquiry_grades).",
                    before_value=grade, after_value=target,
                )

        for applicant, grade, _ in unmatched:
            self.stdout.write(self.style.WARNING(
                f"No match for {applicant.reference_number or applicant.pk} {applicant.child_full_name}: "
                f'"{grade}". Add --map "{grade}=<class>" or fix it in Edit Inquiry.'
            ))

        summary = f"{len(fixable)} {'fixed' if apply else 'fixable'}, {len(unmatched)} with no match."
        if fixable and not apply:
            summary += " Run again with --apply to save the fixes."
        self.stdout.write(self.style.SUCCESS(summary))
