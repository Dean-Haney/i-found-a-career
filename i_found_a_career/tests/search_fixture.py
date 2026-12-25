"""A fictional person's search settings for tests: Sample County, California. Not anyone's real preferences."""
from pathlib import Path

from i_found_a_career.search_settings import settings_for
from i_found_a_career.storage import write_json_atomic

VALUES = {
    "role_terms": ["data analyst", "reporting analyst", "bi analyst", "financial analyst", "business analyst", "systems analyst", "sql developer"],
    "exclude_terms": ["devops", "food safety"], "short_role_words": ["qa", "sql", "bi"], "broad_words": ["analyst", "analytics"],
    "workday_queries": ["analyst", "reporting", "SQL"],
    "area_label": "Sample County", "area_terms": ["sample county"], "places": ["riverton", "lakeview", "fairview", "milton", "maple"],
    "ambiguous_places": ["maple"], "home_state": "california", "home_state_codes": ["ca", "calif", "california"],
    "allow_remote": True, "allow_local": True, "public_agencies": {"sc": "County of Sample", "swd": "Sample Water District"},
    "rh_cities": ["riverton-ca"], "rh_terms": ["data-analyst", "business-analyst"],
    "calcareers_terms": ["data analyst", "business analyst"], "usajobs_terms": ["data analyst", "business analyst"],
    "usajobs_location": "Sample County, California", "usajobs_api_keywords": ["data analyst"],
    "usajobs_api_places": [{"RemoteIndicator": "True"}], "usajobs_api_note": "remote", "pay_points_hourly": [35, 30, 25], "pilot_place": "milton",
}


def install(root: Path):
    write_json_atomic(Path(root) / "config" / "search_settings.json", VALUES)
    return settings_for(root)
