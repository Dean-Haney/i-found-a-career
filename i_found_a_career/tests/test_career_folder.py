"""my_career/ is a copy of the saved profile; nothing is read back from it."""
import json

from i_found_a_career import career_folder
from i_found_a_career.search_settings import settings_for


def test_folder_copies_the_saved_record_and_editing_it_changes_nothing(tmp_path):
    assert career_folder.write(tmp_path) is None
    (tmp_path / "00_profile").mkdir(parents=True)
    record = tmp_path / "00_profile" / "work_preferences.json"
    record.write_text(json.dumps({"target_roles": ["Beekeeper"]}), encoding="utf-8")
    folder = career_folder.write(tmp_path)
    (folder / "1_what_i_want.txt").write_text("not: beekeeper\n", encoding="utf-8")
    settings = settings_for(tmp_path)
    assert "beekeeper" in settings.role_terms and "beekeeper" not in settings.exclude_terms      # from the saved record, not the copy
    career_folder.write(tmp_path)
    assert "Beekeeper" in (folder / "1_what_i_want.txt").read_text(encoding="utf-8")
