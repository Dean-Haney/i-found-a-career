"""Deterministic SYNTHETIC inputs (no real person, employer or posting) for benchmarks and end-to-end tests.

The fictional candidate has facts that are checkable: each fact id, employer, number and tool below is the
ground truth a fidelity check compares model output against.
"""
from __future__ import annotations

PROFILE = {
    "schema_version": 1, "approved": True,
    "identity": {"name": "Jordan Sample", "location": "Sampleville, Exampleland", "phone": "000-000-0000", "email": "jordan@example.invalid"},
    "education": [{"degree": "Bachelor of Science, Example Studies", "school": "Example University"}],
    "service": ["Example Coast Guard (Honorable Discharge)"],
    "skills": ["SQL", "Excel", "Power BI", "Python", "Data Validation", "Reconciliation", "Report Automation", "Process Documentation"],
    "experience": [
        {"id": "indep_2020_present", "employer": "INDEPENDENT ANALYTICS PROJECTS", "location": "", "title": "Independent Analyst / Developer",
         "dates": "2020 - Present", "facts": [
            {"id": "syn_01", "text": "Build Python scripts that collect public data through an API, validate and transform it, and load it into a SQLite database for SQL analysis."},
            {"id": "syn_02", "text": "Create Power BI dashboards and Excel reports from the stored data and schedule an automated email alert for out-of-range values."},
            {"id": "syn_03", "text": "Trace report discrepancies back through logs and processing steps, correct the source, reprocess the data and test before release."}]},
        {"id": "harbor_2016_2020", "employer": "HARBOR LOGISTICS INC", "location": "Sampleville, Exampleland", "title": "Senior Reporting Analyst",
         "dates": "June 2016 - March 2020", "facts": [
            {"id": "har_01", "text": "Produced weekly shipment-cost reports in Excel and SQL for a 12-person operations group."},
            {"id": "har_02", "text": "Reconciled carrier invoices against shipment records and documented 40 recurring discrepancy types."},
            {"id": "har_03", "text": "Wrote Excel VBA macros that reduced a monthly close checklist from six hours to two."},
            {"id": "har_04", "text": "Trained four new analysts on the reporting calendar and data-validation checklist."}]},
        {"id": "quill_2012_2016", "employer": "QUILL MANUFACTURING CO", "location": "Exampleland", "title": "Financial Reporting Analyst",
         "dates": "August 2012 - May 2016", "facts": [
            {"id": "qui_01", "text": "Prepared monthly cost-variance reports for three plants using SQL Server queries and Excel."},
            {"id": "qui_02", "text": "Reconciled inventory subledger balances to the general ledger each month-end."},
            {"id": "qui_03", "text": "Documented the month-end reporting procedure and kept it current as systems changed."}]},
        {"id": "meadow_2009_2012", "employer": "MEADOW HEALTH GROUP", "location": "Sampleville, Exampleland", "title": "Data Analyst",
         "dates": "January 2009 - July 2012", "facts": [
            {"id": "mea_01", "text": "Built Access databases and queries to track clinic appointment volumes."},
            {"id": "mea_02", "text": "Validated monthly data extracts before they were sent to department managers."}]},
        {"id": "tern_2006_2009", "employer": "TERN AVIATION SERVICES", "location": "Exampleland", "title": "Operations Clerk",
         "dates": "2006 - 2009", "facts": [
            {"id": "ter_01", "text": "Maintained maintenance-record spreadsheets and reconciled parts counts weekly."},
            {"id": "ter_02", "text": "Prepared a daily status summary for the operations supervisor."}]},
    ],
}
PREFERENCES = {
    "target_roles": ["Data Analyst", "Reporting Analyst"], "preferred_arrangements": ["full-time", "contract"],
    "preferred_workplace": ["onsite", "hybrid", "remote"], "preferred_locations": ["Sampleville, Exampleland"],
    "target_hourly_when_listed": 40, "schedule_notes": "", "distance_notes": "", "review_required": True,
    "search_strategy": "", "compensation_policy": "The target is a target, not a hard minimum.",
}
_DUTIES = [
    "Develop and maintain recurring operational and financial reports using SQL, Excel and Power BI.",
    "Reconcile data between source systems and reports and document the causes of discrepancies.",
    "Validate incoming data extracts and escalate quality problems to the data owners.",
    "Automate repetitive reporting steps with scripts or macros and document the procedures.",
    "Partner with department managers to define reporting requirements and delivery schedules.",
    "Support month-end close reporting and prepare variance explanations for review.",
    "Maintain data dictionaries and keep process documentation current.",
    "Investigate report errors, correct root causes and verify results before release.",
]
_REQS = [
    "Three or more years of experience in reporting or data analysis.",
    "Strong SQL skills and advanced Excel skills including pivot tables and lookups.",
    "Experience with Power BI or a similar dashboard tool.",
    "Experience reconciling data between systems.",
    "Excellent written communication and documentation skills.",
    "Familiarity with Salesforce or a comparable CRM is a plus.",
    "Experience with Snowflake or a cloud data warehouse is preferred.",
    "Bachelor's degree in a related field or equivalent experience.",
]


def make_job_description(target_chars: int) -> str:
    parts = ["Example Regional Services is hiring a Reporting and Data Analyst for its Sampleville, Exampleland office. "
             "The role supports finance and operations leaders with accurate, timely reporting."]
    i = 0
    while sum(len(p) for p in parts) < target_chars:
        parts.append(f"Responsibilities, section {i // len(_DUTIES) + 1}: " + _DUTIES[i % len(_DUTIES)] + " "
                     "This work is done in a collaborative team and supports decisions across the organization.")
        parts.append(f"Qualifications, section {i // len(_REQS) + 1}: " + _REQS[i % len(_REQS)])
        i += 1
    return "\n\n".join(parts)


def make_packet(target_description_chars: int, job_id: str = "synthetic0001") -> dict:
    return {
        "schema_version": 1, "job_id": job_id,
        "identity": {"company": "Example Regional Services", "title": "Reporting and Data Analyst", "requisition": "SYN-1001"},
        "application": {"source_url": "https://jobs.example.invalid/syn-1001", "source_platform": "example.invalid", "captured_at": "2026-12-21T00:00:00+00:00"},
        "work_terms": {"location": "Sampleville, Exampleland", "remote_status": "Hybrid", "compensation": "$38.00 - $46.00 per hour", "employment_type": "Full-time", "schedule": ""},
        "role": {"description": make_job_description(target_description_chars)},
        "pre_application_match": None,
    }
