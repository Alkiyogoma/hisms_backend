from decimal import Decimal
from django.db import transaction, connection
from django.db.models import Count
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.urls import reverse

from academics.ecd_utils import ecd_template_type_from_class_name
from attendance.models import AttendanceEntry, AttendanceStatus


class ProgressionConfigBlockedError(Exception):
    """Raised when a school-wide configuration gap prevents progression calculation."""
from academics.grading_utils import compute_grade_with_gaps
from academics.models import (
    Term, ExamScore, ReportCard, ReportCardStatus, ScoreStatus, ECDEvaluation, ExamType, get_exam_weights,
    ProgressionConfig, ProgressionCase, ProgressionStatus, ProgressionOutcome, CalculationBasis,
    GradeClass,
)
from students.models import Student, StudentStatus
from users.models import UserRole

@transaction.atomic
def generate_class_reports(term_id, class_name, user):
    term = Term.objects.get(pk=term_id)
    students = Student.objects.filter(class_name=class_name, is_archived=False)
    
    generated_count = 0
    for student in students:
        report, created = ReportCard.objects.get_or_create(
            student=student,
            term=term,
            defaults={"generated_by": user, "status": ReportCardStatus.DRAFT}
        )
        
        # detect ECD class type using the shared utility
        ecd_tpl = ecd_template_type_from_class_name(class_name)
        report.is_ecd_report = ecd_tpl is not None

        if ecd_tpl:
            report.ecd_template_type = ecd_tpl
        else:
            # FR-ACAD-014: Check that all submitted exam scores are approved before generating
            from academics.models import ScoreStatus
            # Remark-only subjects take no marks; leftover marks on them never block.
            pending_scores = ExamScore.objects.filter(
                student=student, term=term,
                status__in=[ScoreStatus.SUBMITTED, ScoreStatus.RETURNED]
            ).mark_bearing()
            if pending_scores.exists():
                # Skip this student  scores not yet approved by HOD
                continue

            # FR-ACAD-014: Check that teacher comment is complete (min 50 chars)
            if len((report.teacher_comments or "").strip()) < 50:
                # Skip this student  comment not yet entered
                continue

            # Exam average: approved, mark-bearing subjects only, and only once
            # every one is fully assessed (None until then).
            from academics.score_progress import exam_summary
            report.overall_average = exam_summary(student, term)["average"]

        report.save()

        # FR-ATT-013: Populate attendance summary for this report card
        report.populate_attendance_summary()

        generated_count += 1
        
    if generated_count > 0:
        from audit.models import log_event
        log_event(
            actor=user,
            action_type="REPORTS_GENERATED",
            model_name="ReportCard",
            object_id=term.pk,
            description=f"Generated {generated_count} term report(s) for {class_name} in {term.name}",
        )
    
    return generated_count

def recalculate_report_card_average(report_card):
    """FR-ACAD-003: Recalculate weighted average on any underlying score correction.
    Called automatically after a score is corrected or approved so the ReportCard
    always reflects current scores.
    """
    if report_card.is_ecd_report:
        return

    # Approved, mark-bearing subjects only; None until the term is fully assessed.
    from academics.score_progress import exam_summary
    report_card.overall_average = exam_summary(report_card.student, report_card.term)["average"]
    report_card.save(update_fields=["overall_average", "updated_at"])


def ecd_report_gaps(report_card):
    """What still stops an ECD report going forward ([] when complete):
    unrated report lines and a class teacher's comment under 50 characters."""
    from academics import ecd_report

    gaps = []
    class_type = report_card.ecd_template_type or ecd_report.class_type_of(report_card.student.class_name)
    if class_type:
        structure = ecd_report.ReportStructure(class_type, ecd_report.term_number_of(report_card.term))
        missing = ecd_report.missing_lines(structure, ecd_report.values_for(report_card))
        if missing:
            gaps.append(f"{len(missing)} report line(s) not rated")
    if len((report_card.teacher_comments or "").strip()) < 50:
        gaps.append("class teacher's comment is under 50 characters")
    return gaps


def exam_report_gaps(report_card):
    """What still stops a marked (Primary / Lower Secondary) report going
    forward ([] when complete): scores waiting for review, subjects with no
    approved scores or term remark, and a comment under 50 characters."""
    from academics.models import ScoreStatus
    from academics.score_progress import student_progress

    gaps = []
    pending = (
        ExamScore.objects.filter(
            student=report_card.student, term=report_card.term,
            status__in=[ScoreStatus.SUBMITTED, ScoreStatus.RETURNED],
        ).mark_bearing().values_list("subject_name", flat=True).distinct()
    )
    if pending:
        gaps.append(f"scores still waiting for review in: {', '.join(sorted(set(pending)))}")
    progress = student_progress(report_card.student, report_card.term)
    missing_remarks = sorted(
        n for n, info in progress["subjects"].items()
        if info.get("remark_only") and info["status"] != ScoreStatus.APPROVED
    )
    missing = sorted(
        n for n, info in progress["subjects"].items()
        if not info.get("remark_only")
        and info["status"] != ScoreStatus.APPROVED and info["approved_average"] is None
    )
    if missing:
        gaps.append(f"no approved scores yet for: {', '.join(missing)}")
    if missing_remarks:
        gaps.append(f"no term remark yet for: {', '.join(missing_remarks)}")
    if len((report_card.teacher_comments or "").strip()) < 50:
        gaps.append("class teacher's comment is under 50 characters")
    return gaps


def hod_approve_report(report_card, user):
    """HOD approval: the first gate for every report (ECD, Primary and Lower
    Secondary), before the Head of School approves and publishes it. The
    report must be submitted by the class teacher, complete, and in the
    approver's section. The approval is stored on ``ecd_hod_approved_by``
    (named when only ECD had this step)."""
    from academics.approval_policy import approver_class_names, can_approve_grades
    from audit.models import log_event

    name = f"{report_card.student.first_name} {report_card.student.last_name}"
    if not can_approve_grades(user):
        raise ValidationError("Only a Head of Department or the Head of School can approve reports.")
    scope = approver_class_names(user)
    if scope is not None and report_card.student.class_name not in scope:
        raise ValidationError(f"{name} ({report_card.student.class_name}) is outside your section.")
    if report_card.status == ReportCardStatus.PUBLISHED:
        raise ValidationError(f"{name}'s report is already published.")
    if report_card.status != ReportCardStatus.PENDING_SIGN_OFF:
        raise ValidationError(f"{name}'s report has not been submitted by the class teacher yet.")
    if report_card.ecd_hod_approved_by_id:
        raise ValidationError(f"{name}'s report is already approved.")
    gaps = ecd_report_gaps(report_card) if report_card.is_ecd_report else exam_report_gaps(report_card)
    if gaps:
        raise ValidationError(f"{name}'s report is incomplete: " + "; ".join(gaps) + ".")

    report_card.ecd_hod_approved_by = user
    report_card.ecd_hod_approved_at = timezone.now()
    report_card.save(update_fields=["ecd_hod_approved_by", "ecd_hod_approved_at", "updated_at"])
    log_event(
        actor=user,
        action_type="ECD_REPORT_APPROVED" if report_card.is_ecd_report else "REPORT_HOD_APPROVED",
        model_name="ReportCard",
        object_id=report_card.pk, description=f"Report approved by HOD: {report_card.student.admission_no}",
    )


# Kept for callers from when only ECD reports had an HOD step.
ecd_hod_approve_report = hod_approve_report


def report_guardians(student):
    """Who is told when a report is published: the primary parents, or every
    linked parent when none is marked primary (otherwise nobody hears)."""
    from students.models import ParentGuardian

    linked = ParentGuardian.objects.filter(studentguardian__student=student)
    primary = linked.filter(studentguardian__is_primary=True)
    return (primary if primary.exists() else linked).distinct()


@transaction.atomic
def sign_off_report(report_card, user):
    # GRD-015: Only HOS or Super Admin may sign off reports.
    if getattr(user, "role", None) not in {UserRole.HEAD_OF_SCHOOL, UserRole.SUPER_ADMIN}:
        raise ValidationError("Only HOS or Super Admin may sign off and publish reports.")

    if report_card.status != ReportCardStatus.PENDING_SIGN_OFF and report_card.status != ReportCardStatus.DRAFT:
        raise ValidationError("Report is already published or not ready for sign-off.")

    # Term date gate: block sign-off before grading deadline
    from django.utils import timezone as _tz
    today = _tz.localdate()
    term = report_card.term
    if term:
        grading_dl = getattr(term, "grading_deadline", None)
        endterm_end = getattr(term, "endterm_exam_end_date", None)
        if grading_dl and today < grading_dl:
            raise ValidationError(
                f"Reports cannot be published before the grading deadline ({grading_dl.strftime('%d %b %Y')}). "
                f"Contact your admin to adjust the term dates."
            )
        if endterm_end and today < endterm_end:
            raise ValidationError(
                f"Reports cannot be published before endterm exams end ({endterm_end.strftime('%d %b %Y')}). "
                f"Please wait until all exam scores are finalised."
            )

    # FR-ACAD-006: Two-gate enforcement -- HOD must approve all submitted
    # exam scores before HOS can sign off the report card.
    # Only check scores that have been submitted for review (SUBMITTED or RETURNED),
    # not DRAFT scores that haven't been submitted yet.
    if report_card.student and not report_card.is_ecd_report:
        from academics.models import ScoreStatus
        pending_review = ExamScore.objects.filter(
            student=report_card.student,
            term=report_card.term,
            status__in=[ScoreStatus.SUBMITTED, ScoreStatus.RETURNED],
        ).mark_bearing()  # leftover marks on remark-only subjects never block
        if pending_review.exists():
            pending_subjects = pending_review.values_list("subject_name", flat=True).distinct()
            raise ValidationError(
                f"Cannot sign off: {report_card.student.first_name}'s exam scores "
                f"are pending HOD review for: {', '.join(pending_subjects)}. "
                f"All submitted scores must be approved before sign-off."
            )

        # A report is complete only when every subject has approved scores.
        from academics.score_progress import student_progress
        progress = student_progress(report_card.student, report_card.term)
        missing_remarks = sorted(
            name for name, info in progress["subjects"].items()
            if info.get("remark_only") and info["status"] != ScoreStatus.APPROVED
        )
        missing = sorted(
            name for name, info in progress["subjects"].items()
            if not info.get("remark_only")
            and info["status"] != ScoreStatus.APPROVED and info["approved_average"] is None
        )
        gaps = []
        if missing:
            gaps.append(f"no approved scores yet for: {', '.join(missing)}")
        if missing_remarks:
            gaps.append(f"no term remark yet for: {', '.join(missing_remarks)}")
        if gaps:
            raise ValidationError(
                f"Cannot sign off: {report_card.student.first_name}'s report is incomplete: "
                + "; ".join(gaps) + "."
            )

    # ECD two-gate: the class teacher submits, the ECD HOD approves, then the
    # Head of School publishes. Every line must be rated and commented.
    if report_card.is_ecd_report:
        name = f"{report_card.student.first_name} {report_card.student.last_name}"
        if not report_card.ecd_hod_approved_by_id:
            raise ValidationError(f"{name}'s ECD report is waiting for ECD HOD approval.")
        gaps = ecd_report_gaps(report_card)
        if gaps:
            raise ValidationError(f"{name}'s report is incomplete: " + "; ".join(gaps) + ".")

    # Validation gate: Primary/Secondary mandatory comments
    if not report_card.is_ecd_report:
        if len((report_card.teacher_comments or "").strip()) < 50:
            raise ValidationError(f"Mandatory teacher comment (min 50 chars) is missing for {report_card.student.first_name} {report_card.student.last_name}.")
        # Every section: the HOD approves before the Head of School publishes.
        if not report_card.ecd_hod_approved_by_id:
            raise ValidationError(
                f"{report_card.student.first_name} {report_card.student.last_name}'s report is waiting for HOD approval."
            )

    report_card.populate_attendance_summary()

    # Exam average from approved, mark-bearing subjects; None while incomplete.
    if not report_card.is_ecd_report:
        from academics.score_progress import exam_summary
        report_card.overall_average = exam_summary(report_card.student, report_card.term)["average"]

    report_card.status = ReportCardStatus.PUBLISHED
    report_card.signed_off_by = user
    report_card.signed_off_at = timezone.now()
    report_card.published_at = timezone.now()
    report_card.save()
    
    from audit.models import log_event
    log_event(
        actor=user,
        action_type="REPORT_SIGNOFF",
        model_name="ReportCard",
        object_id=report_card.pk,
        description=f"Academic sign-off for term report: {report_card.student.admission_no}",
    )
    
    # NOTIF-07: Fire parent notification (in-app, email, and SMS fallback)
    # Parents now sign in to the parent portal, so link straight to the report there.
    from communications.email_service import send_parent_notification, dispatch_notification
    report_url = reverse(
        "parent_portal:report_card",
        kwargs={"student_id": report_card.student_id, "report_id": report_card.pk},
    )
    for guardian in report_guardians(report_card.student):
        send_parent_notification(
            guardian=guardian,
            title="Term Report Published",
            message=f"The term report for {report_card.student.first_name} is now available.",
            link=report_url,
            actor=user
        )

    # Let the teacher who generated the report know, in the inbox only (no
    # email): it needs no action. Nobody is told about their own sign-off.
    teacher = report_card.generated_by
    if teacher and teacher.pk != user.pk:
        dispatch_notification(
            user=teacher,
            title="Report Signed Off",
            message=f"The term report for {report_card.student.first_name} has been signed off and published by {user.get_full_name()}.",
            link="/academics/reports/",
            actor=user,
            send_email=False,
        )

@transaction.atomic
def reject_report_for_edit(report_card, user, reason="", subjects=None):
    """
    Returns a report to DRAFT status so the teacher can re-edit it.

    Only the scores of the named ``subjects`` are reopened (marked RETURNED with
    the reason); every other subject keeps its approval and lock. With no
    subjects the report is returned for comments only and no score changes.
    """
    if getattr(user, "role", None) not in {
        UserRole.HEAD_OF_SCHOOL, UserRole.SUPER_ADMIN, UserRole.PRIMARY_HOD,
        UserRole.ECD_HOD, UserRole.LOWER_SECONDARY_HOD,
    }:
        raise ValidationError("Only HOS, Super Admin, or HOD may reject reports.")

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Give a reason so the teacher knows what to correct.")

    if report_card.status == ReportCardStatus.PUBLISHED:
        raise ValidationError(
            "This report is already published. Revoke the sign-off first, then return it for correction."
        )

    report_card.status = ReportCardStatus.DRAFT
    report_card.signed_off_by = None
    report_card.signed_off_at = None
    # A corrected ECD report goes back through ECD HOD approval.
    report_card.ecd_hod_approved_by = None
    report_card.ecd_hod_approved_at = None
    # Preserve existing comments but unlock them so the teacher can edit.
    report_card.comments_submitted = False
    # Kept on the report so the teacher sees what to correct.
    report_card.return_reason = reason
    report_card.returned_by = user
    report_card.returned_at = timezone.now()
    report_card.save()

    # Reopen only the subjects the reviewer picked.
    from academics.models import ScoreStatus
    subjects = [s for s in (subjects or []) if s]
    subject_teacher_ids = set()
    if subjects:
        reopened = ExamScore.objects.filter(
            student=report_card.student, term=report_card.term, subject_name__in=subjects,
        )
        subject_teacher_ids = set(reopened.values_list("entered_by_id", flat=True))
        reopened.update(
            status=ScoreStatus.RETURNED,
            is_locked=False,
            correction_reason=reason,
            updated_at=timezone.now(),
        )

    from audit.models import log_event
    log_event(
        actor=user,
        action_type="REPORT_REJECTED",
        model_name="ReportCard",
        object_id=report_card.pk,
        description=(
            f"Report returned for edit: {report_card.student.admission_no}. "
            f"Subjects reopened: {', '.join(subjects) if subjects else 'none (comments only)'}. "
            f"Reason: {reason}"
        ),
    )

    # Notify teacher
    from communications.email_service import dispatch_notification
    # Find the teacher who generated it or is assigned to the class
    from users.models import User
    recipient_ids = set(subject_teacher_ids)
    if report_card.generated_by_id:
        recipient_ids.add(report_card.generated_by_id)
    subject_note = f"\nSubjects to correct: {', '.join(subjects)}" if subjects else ""
    for teacher in User.objects.filter(pk__in=recipient_ids):
        dispatch_notification(
            user=teacher,
            title="Report Returned for Edit",
            message=f"The term report for {report_card.student.first_name} has been returned for correction by {user.get_full_name()}.{subject_note}\n\nReason: {reason}",
            link="/academics/ecd-assessment/" if report_card.is_ecd_report else "/academics/primary-assessment/",
            actor=user
        )


@transaction.atomic
def revoke_report_signoff(report_card, user, reason=""):
    """
    GRD-016: Revoke a PUBLISHED report back to PENDING_SIGN_OFF.
    Only HOS or Super Admin may revoke. Requires a reason.
    """
    if not reason or not reason.strip():
        raise ValidationError("A reason is required to revoke a report sign-off.")

    if getattr(user, "role", None) not in {UserRole.HEAD_OF_SCHOOL, UserRole.SUPER_ADMIN}:
        raise ValidationError("Only HOS or Super Admin may revoke a signed-off report.")

    if report_card.status != ReportCardStatus.PUBLISHED:
        raise ValidationError("Only published reports can have their sign-off revoked.")

    report_card.status = ReportCardStatus.PENDING_SIGN_OFF
    report_card.signed_off_by = None
    report_card.signed_off_at = None
    report_card.published_at = None
    report_card.save()

    from audit.models import log_event
    log_event(
        actor=user,
        action_type="REPORT_SIGNOFF_REVOKED",
        model_name="ReportCard",
        object_id=report_card.pk,
        description=f"Report sign-off revoked for {report_card.student.admission_no}. Reason: {reason}",
    )

    # Notify teacher
    from communications.email_service import dispatch_notification
    teacher = report_card.generated_by
    if teacher:
        dispatch_notification(
            user=teacher,
            title="Report Sign-off Revoked",
            message=(
                f"The sign-off for {report_card.student.first_name}'s term report has been revoked "
                f"by {user.get_full_name()}.\n\nReason: {reason}"
            ),
            link="/academics/primary-assessment/",
            actor=user
        )


@transaction.atomic
def calculate_progression_cases(config: ProgressionConfig, triggered_by, recalculate=False) -> dict:
    """
    Phase Two: For every ACTIVE student in the *from* academic year, compute
    their overall average (from the latest published report card) and attendance
    rate, compare against config thresholds, and create ProgressionCase rows.

    When recalculate=True, only students whose case is still in 'calculated'
    status are affected. Cases past that status are left untouched.

    Uses batch queries (Item 10) to avoid N+1 patterns.
    Attendance and report card data fetched via two GROUP BY aggregate queries
    and a Subquery annotation respectively  no per-student method calls.
    Academic year boundary (Item 17) derived from actual term dates, not guessed
    Jan–Dec; raises ProgressionConfigBlockedError if no term has usable dates.

    Returns a summary dict with counts.
    """
    from_year = config.academic_year_from
    students = Student.objects.filter(
        academic_year=from_year,
        is_archived=False,
        status=StudentStatus.ACTIVE,
    ).select_related("academic_year").order_by("class_name", "last_name")

    # Item 8: When recalculating, only touch cases still in 'calculated' status
    if recalculate:
        existing_calc_ids = set(
            ProgressionCase.objects.filter(
                progression_config=config,
                status=ProgressionStatus.CALCULATED,
            ).values_list("student_id", flat=True)
        )

    grade_order = list(
        GradeClass.objects.filter().order_by("sort_order", "name").values_list("name", flat=True)
    )
    grade_index = {name: i for i, name in enumerate(grade_order)}
    is_final_grade = {name: (i == len(grade_order) - 1) for i, name in enumerate(grade_order)}

    # Item 10: Batch-fetch latest published report card per student in one query
    from django.db.models import OuterRef, Subquery
    latest_report_subquery = ReportCard.objects.filter(
        student=OuterRef("pk"),
        status=ReportCardStatus.PUBLISHED,
    ).order_by("-term__end_date")

    students_with_report = students.annotate(
        latest_report_avg=Subquery(latest_report_subquery.values("overall_average")[:1]),
        latest_report_id=Subquery(latest_report_subquery.values("pk")[:1]),
    )

    # Item 17: Determine academic year boundary.
    # Prefer AcademicYear-level start_date/end_date when populated.
    # Fall back to aggregating term dates (earliest start, latest end).
    # If neither source yields usable dates, raise a configuration blocker.
    year_start = from_year.start_date
    year_end = from_year.end_date

    if year_start is None or year_end is None:
        from django.db.models import Min, Max
        date_range = Term.objects.filter(
            academic_year=from_year,
            start_date__isnull=False,
            end_date__isnull=False,
        ).aggregate(
            year_start=Min("start_date"),
            year_end=Max("end_date"),
        )
        year_start = date_range["year_start"]
        year_end = date_range["year_end"]

    if year_start is None or year_end is None:
        raise ProgressionConfigBlockedError(
            f"Academic year '{from_year}' has no start/end dates configured. "
            f"Set AcademicYear dates or configure term dates before running progression calculation."
        )

    student_ids = list(students.values_list("pk", flat=True))
    total_entries = dict(
        AttendanceEntry.objects.filter(
            student_id__in=student_ids,
            date__range=[year_start, year_end],
        ).values("student_id").annotate(count=Count("pk")).values_list("student_id", "count")
    )
    present_entries = dict(
        AttendanceEntry.objects.filter(
            student_id__in=student_ids,
            date__range=[year_start, year_end],
            status__in=[AttendanceStatus.PRESENT, AttendanceStatus.LATE],
        ).values("student_id").annotate(count=Count("pk")).values_list("student_id", "count")
    )

    created_count = 0
    skipped_count = 0
    failed_details = []

    # Item 10: Pre-fetch all existing cases for this config in one query so
    # the per-student loop can decide create vs. update without an extra SELECT.
    existing_case_map = {
        c.student_id: c
        for c in ProgressionCase.objects.filter(progression_config=config)
    }

    for student in students_with_report:
        current_class = student.class_name
        current_idx = grade_index.get(current_class)

        if current_idx is None:
            skipped_count += 1
            continue

        # Item 8: Skip if recalculating and case is past 'calculated'
        if recalculate and student.pk not in existing_calc_ids:
            skipped_count += 1
            continue

        # 1. Overall average from batch-annotated report card
        avg = float(student.latest_report_avg) if student.latest_report_avg is not None else None

        # 2. Attendance rate from batch-fetched counts (Item 11: direct call, no hasattr)
        total_att = total_entries.get(student.pk, 0)
        present_att = present_entries.get(student.pk, 0)
        att_rate = round((present_att / total_att) * 100, 1) if total_att > 0 else None

        # 3. Calculation basis  missing grade or attendance data = INCOMPLETE
        if avg is None or att_rate is None:
            calc_basis = CalculationBasis.INCOMPLETE
        else:
            calc_basis = CalculationBasis.COMPLETE

        # 4. System-suggested outcome
        if is_final_grade.get(current_class, False):
            suggested = ProgressionOutcome.GRADUATE
        elif avg is not None and att_rate is not None:
            meets_avg = avg >= config.minimum_average
            meets_att = att_rate >= config.minimum_attendance
            if meets_avg and meets_att:
                suggested = ProgressionOutcome.PROMOTE
            elif avg < config.retention_threshold:
                suggested = ProgressionOutcome.RETAIN
            else:
                suggested = ProgressionOutcome.PROMOTE_WITH_CONDITIONS
        else:
            suggested = None

        defaults = {
            "calculated_average": avg,
            "calculated_attendance_rate": att_rate,
            "calculation_basis": calc_basis,
            "system_suggested_outcome": suggested,
            "status": ProgressionStatus.CALCULATED,
        }

        # Item 9: Per-student failure isolation  one student's DB error doesn't
        # crash the batch; failure recorded in recalc_failed_details.
        # Item 10: Direct create/update (not update_or_create) to eliminate the
        # extra SELECT + extra SAVEPOINT that update_or_create always emits.
        try:
            with transaction.atomic():
                existing = existing_case_map.get(student.pk)
                if existing is not None:
                    for key, val in defaults.items():
                        setattr(existing, key, val)
                    existing.save(update_fields=list(defaults.keys()))
                else:
                    ProgressionCase.objects.create(
                        student=student,
                        progression_config=config,
                        **defaults,
                    )
            created_count += 1
        except Exception as e:
            failed_details.append({
                "student_id": student.pk,
                "reason": str(e),
                "student_name": str(student),
            })
            skipped_count += 1

    return {
        "created": created_count,
        "skipped": skipped_count,
        "total": created_count + skipped_count,
        "failed_details": failed_details,
    }


def amend_approved_score(score, new_score, reason, user, request=None):
    """Change a score after HOD approval (Head of School / Super Admin only).

    A reason is mandatory; nothing is saved without one. The previous mark,
    new mark, who, when and why are kept as an ExamScoreAmendment row.
    """
    from academics.approval_policy import can_amend_approved_grades
    from academics.models import ExamScoreAmendment
    from audit.models import log_event

    if not can_amend_approved_grades(user):
        raise ValidationError("Only the Head of School or Super Admin can change an approved grade.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("A reason is required to change an approved grade.")
    try:
        new_score = Decimal(str(new_score).strip())
    except ArithmeticError:
        raise ValidationError("Enter the new mark as a whole number.")
    if not new_score.is_finite():
        raise ValidationError("Enter the new mark as a whole number.")

    with transaction.atomic():
        score = ExamScore.objects.select_for_update().select_related("student", "term").get(pk=score.pk)
        if score.status != ScoreStatus.APPROVED:
            raise ValidationError("Only HOD-approved grades can be changed here.")
        old_score = score.score
        if new_score == old_score:
            raise ValidationError("The new mark is the same as the current mark.")
        score.score = new_score
        score.full_clean()  # range + whole-number checks
        score.save(update_fields=["score", "updated_at"])
        amendment = ExamScoreAmendment.objects.create(
            score=score, previous_score=old_score, new_score=new_score,
            reason=reason, changed_by=user,
        )
        log_event(
            actor=user,
            action_type="EXAM_SCORE_CORRECTED",
            model_name="ExamScore",
            object_id=score.pk,
            description=(
                f"Approved score changed from {old_score} to {new_score} for "
                f"{score.student.admission_no} in {score.subject_name} ({score.exam_type}). Reason: {reason}"
            ),
            before_value=str(old_score),
            after_value=str(new_score),
            request=request,
        )

    rc = ReportCard.objects.filter(student=score.student, term=score.term).first()
    if rc:
        recalculate_report_card_average(rc)
    return amendment
