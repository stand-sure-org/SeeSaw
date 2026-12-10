"""``seesaw doctor`` (AC7.1, PLAN K9b): a read-only checklist of everything capture and the
gate need on this Mac. See ``checks`` for where each fact comes from."""

from seesaw.doctor.checks import DoctorDeps, run_doctor
from seesaw.doctor.report import Check, Report, Status

__all__ = ["Check", "DoctorDeps", "Report", "Status", "run_doctor"]
