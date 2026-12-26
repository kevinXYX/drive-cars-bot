"""Config loading and validation: the shipped pack loads clean, and every kind of mistake gets a clear message."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from drivecars import config as cfg
from drivecars.cli import main
from drivecars.config import (
    KNOWN_PARSERS,
    SCHEMA_MODELS,
    ConfigError,
    Loaded,
    load_config,
    schema_text,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
RunCli = Callable[..., tuple[int, str, str]]

DRIVECARS = "config/drivecars.yaml"
PACK = "config/pack.yaml"
SOURCES = "config/sources.yaml"
SKILL = "skills/drive-cars/SKILL.md"


def edit(root: Path, rel: str, old: str, new: str) -> None:
    """Replace the first occurrence of ``old`` in a workspace file; fail loudly if it is not there."""
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not found in {rel}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def load_error(root: Path) -> ConfigError:
    """Load the pack and return the ConfigError it must raise."""
    with pytest.raises(ConfigError) as info:
        load_config(root)
    return info.value


def rules_block(skill_text: str) -> str:
    match = re.search(r"^```yaml drivecars-rules[ \t]*\n(.*?)^```", skill_text, re.M | re.S)
    assert match
    return match.group(1)


# -- the shipped pack ---------------------------------------------------------------------------------------


def test_shipped_pack_loads_clean(workspace: Path) -> None:
    loaded = load_config(workspace)
    assert isinstance(loaded, Loaded)
    assert loaded.warnings == []
    assert set(loaded.bots) == {"matcher", "writer", "triage", "tone_check", "mapper"}
    assert loaded.app.pipeline.rank == "matcher"
    assert loaded.pack.name == "drive-cars"
    assert set(loaded.sources.listing_sources) == {"source_a", "source_b", "source_c", "source_d"}
    assert loaded.rules.shortlist.size == 5
    assert [c.id for c in loaded.rules.checks][:2] == ["make_model", "variant"]


def test_bots_carry_meta_and_body(workspace: Path) -> None:
    bots = load_config(workspace).bots
    writer = bots["writer"]
    assert writer.meta.responsibility == "write"
    assert writer.meta.effort == "low"
    assert writer.meta.skills == ["skills/drive-cars"]
    assert writer.body.startswith("You write for Drive Cars")
    assert writer.file == "bots/writer.md"
    matcher = bots["matcher"].meta
    assert (matcher.effort_when_large, matcher.large_input_items) == ("medium", 4)
    assert bots["triage"].meta.effort is None
    assert bots["tone_check"].meta.enabled is False


def test_skill_texts_map_folder_to_full_skill_file(workspace: Path) -> None:
    loaded = load_config(workspace)
    assert list(loaded.skill_texts) == ["skills/drive-cars"]
    text = loaded.skill_texts["skills/drive-cars"]
    assert text.startswith("---\nname: drive-cars")
    assert "## Tone" in text and "drivecars-rules" in text


def test_default_order_models_both_shapes(workspace: Path) -> None:
    order = load_config(workspace).rules.shortlist.default_order
    assert order[0] == "stated_need"
    assert [(o.field, o.desc) for o in order[1:]] == [
        ("year", True),
        ("km", False),
        ("price", False),
        ("id", False),
    ]


def test_check_types_are_modelled(workspace: Path) -> None:
    checks = {c.id: c for c in load_config(workspace).rules.checks}
    assert checks["make_model"].item == ["make", "model"]  # type: ignore[union-attr]
    assert checks["variant"].request == "variant_keywords"  # type: ignore[union-attr]
    assert checks["budget"].if_missing == "price_not_listed"  # type: ignore[union-attr]
    assert checks["sold"].scope == "unit"
    assert checks["stale"].max_days == 30  # type: ignore[union-attr]


def test_rules_hash_is_sha256_of_the_block_and_follows_it(workspace: Path) -> None:
    first = load_config(workspace).rules_hash
    assert re.fullmatch(r"[0-9a-f]{64}", first)
    block = rules_block((workspace / SKILL).read_text(encoding="utf-8"))
    assert first == hashlib.sha256(block.encode("utf-8")).hexdigest()
    edit(workspace, SKILL, "  size: 5", "  size: 6")
    changed = load_config(workspace)
    assert changed.rules_hash != first
    assert changed.rules.shortlist.size == 6


def test_rules_hash_ignores_prose_outside_the_block(workspace: Path) -> None:
    first = load_config(workspace).rules_hash
    edit(workspace, SKILL, "## Tone", "## Tone of voice")
    assert load_config(workspace).rules_hash == first


def test_known_parsers_match_the_spec() -> None:
    assert set(KNOWN_PARSERS) == {
        "int", "number", "money", "km", "date", "key", "text", "enum", "location", "catalog_text", "regex",
    }  # fmt: skip


# -- common config errors -----------------------------------------------------------------------------------


def test_bad_effort_names_file_and_key(workspace: Path) -> None:
    edit(workspace, "bots/writer.md", "effort: low", "effort: huge")
    err = load_error(workspace)
    assert str(err) == "bots/writer.md: effort: must be one of low, medium, high, xhigh, max, or null"


def test_skill_without_rules_block(workspace: Path) -> None:
    path = workspace / SKILL
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: text.index("```yaml drivecars-rules")], encoding="utf-8")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: drivecars-rules: block not found")


def test_unknown_bot_in_pipeline(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "rank: matcher", "rank: nobody")
    assert str(load_error(workspace)) == "config/drivecars.yaml: pipeline.rank: unknown bot 'nobody'"


def test_disabled_bot_wired_to_triage(workspace: Path) -> None:
    edit(workspace, "bots/triage.md", "enabled: true", "enabled: false")
    message = str(load_error(workspace))
    assert message.startswith("config/drivecars.yaml: pipeline.triage: bot 'triage' is disabled")
    assert "bots/triage.md" in message


def test_wrong_responsibility_in_pipeline(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "rank: matcher", "rank: writer")
    message = str(load_error(workspace))
    assert message == "config/drivecars.yaml: pipeline.rank: bot 'writer' has responsibility 'write', not 'rank'"


def test_review_entries_are_checked(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "review: []", "review: [tone_check]")
    assert "pipeline.review[0]: bot 'tone_check' is disabled" in str(load_error(workspace))
    edit(workspace, "bots/tone_check.md", "enabled: false", "enabled: true")
    assert load_config(workspace).app.pipeline.review == ["tone_check"]
    edit(workspace, DRIVECARS, "review: [tone_check]", "review: [writer]")
    assert "pipeline.review[0]: bot 'writer' has responsibility 'write', not 'review'" in str(load_error(workspace))


@pytest.mark.parametrize("key", ["temperature", "top_p", "top_k", "budget_tokens", "thinking"])
def test_keys_the_api_rejects_get_a_specific_error(workspace: Path, key: str) -> None:
    edit(workspace, "bots/matcher.md", "max_tokens: 16000", f"max_tokens: 16000\n{key}: 0.2")
    assert str(load_error(workspace)) == f"bots/matcher.md: {key}: not supported on this API version"


def test_unpriced_model_is_a_config_error(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "model: claude-opus-5-5", "model: claude-opus-9")
    assert str(load_error(workspace)) == (
        "bots/matcher.md: model: claude-opus-9 has no price: add a row for it under "
        "prices_usd_per_mtok in config/drivecars.yaml"
    )


def test_unpriced_fallback_and_escalation_models_are_config_errors(workspace: Path) -> None:
    edit(workspace, "bots/triage.md", "escalate_model: claude-sonnet-5-5", "escalate_model: claude-x")
    edit(workspace, "bots/writer.md", "fallback_models: [claude-sonnet-5-5]", "fallback_models: [claude-y]")
    lines = load_error(workspace).lines
    assert any(line.startswith("bots/triage.md: escalate_model: claude-x has no price") for line in lines)
    assert any(line.startswith("bots/writer.md: fallback_models[0]: claude-y has no price") for line in lines)
    assert all("prices_usd_per_mtok" in line for line in lines)
    assert len(lines) == 2


def test_a_priced_model_can_be_added_in_config_only(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "model: claude-opus-5-5", "model: claude-opus-9")
    edit(
        workspace,
        DRIVECARS,
        "  claude-haiku-5-5:",
        "  claude-opus-9:     {input: 9.00, output: 45.00, cache_write: 11.25, cache_read: 0.90}\n  claude-haiku-5-5:",
    )
    edit(workspace, "bots/matcher.md", "server_fallback: true", "server_fallback: false")  # an unknown model cannot use it
    assert load_config(workspace).warnings == []


def test_day_cost_cap_defaults_to_none_and_the_pack_sets_it(workspace: Path) -> None:
    assert load_config(workspace).app.limits.max_cost_usd_per_day == 5.0
    edit(workspace, DRIVECARS, "  max_cost_usd_per_day: 5.00\n", "")
    assert load_config(workspace).app.limits.max_cost_usd_per_day is None
    edit(
        workspace,
        DRIVECARS,
        "  max_cost_usd_per_run: 2.00\n",
        "  max_cost_usd_per_run: 2.00\n  max_cost_usd_per_day: null\n",
    )
    assert load_config(workspace).app.limits.max_cost_usd_per_day is None
    edit(workspace, DRIVECARS, "  max_cost_usd_per_day: null", "  max_cost_usd_per_day: -1")
    assert "limits.max_cost_usd_per_day" in str(load_error(workspace))


def test_check_with_unknown_item_field(workspace: Path) -> None:
    edit(workspace, SKILL, "item: price\n    limit: budget", "item: colour\n    limit: budget")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: checks.budget.item: unknown item field 'colour'")


def test_check_with_unknown_request_field(workspace: Path) -> None:
    edit(workspace, SKILL, "limit: max_km", "limit: kilometres")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: checks.km.limit: unknown request field 'kilometres'")


def test_bad_flag_pattern_is_named(workspace: Path) -> None:
    edit(workspace, SKILL, "- '\\bgift ?cards?\\b'", "- '('")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: flags.deposit_request.patterns[")
    assert "invalid regex '('" in message


def test_unknown_parser_names_source_and_key(workspace: Path) -> None:
    edit(workspace, SOURCES, "odometer,    parse: km}", "odometer,    parse: miles}")
    message = str(load_error(workspace))
    assert message.startswith("config/sources.yaml: listing_sources.source_a.fields.km.parse: must be one of int,")
    assert "catalog_text" in message


def test_unknown_top_level_key(workspace: Path) -> None:
    path = workspace / DRIVECARS
    path.write_text(path.read_text(encoding="utf-8") + "\ncolour: red\n", encoding="utf-8")
    message = str(load_error(workspace))
    assert message.startswith("config/drivecars.yaml: colour: unknown key")
    assert "allowed:" in message


def test_unknown_key_suggests_the_close_match(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "paused: false", "pausd: false")
    lines = load_error(workspace).lines
    assert "pausd: unknown key; did you mean 'paused'?" in lines[0]  # the typo comes first
    assert "config/drivecars.yaml: paused: is required" in lines  # reported together, so one pass fixes both


# -- bots ---------------------------------------------------------------------------------------------------


def test_bot_name_must_match_file(workspace: Path) -> None:
    edit(workspace, "bots/writer.md", "name: writer", "name: scribe")
    assert str(load_error(workspace)) == "bots/writer.md: name: must equal the file name ('writer')"


def test_bot_without_front_matter(workspace: Path) -> None:
    (workspace / "bots" / "writer.md").write_text("Just a prompt.\n", encoding="utf-8")
    assert str(load_error(workspace)).startswith("bots/writer.md: front matter: missing")


def test_bot_with_unclosed_front_matter(workspace: Path) -> None:
    (workspace / "bots" / "writer.md").write_text("---\nname: writer\n", encoding="utf-8")
    assert str(load_error(workspace)).startswith("bots/writer.md: front matter: not closed")


def test_bot_with_empty_body(workspace: Path) -> None:
    path = workspace / "bots" / "mapper.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: text.index("---", 4) + 3] + "\n", encoding="utf-8")
    assert str(load_error(workspace)).startswith("bots/mapper.md: body: empty")


def test_missing_bot_key_is_named(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "max_tokens: 16000\n", "")
    assert str(load_error(workspace)) == "bots/matcher.md: max_tokens: is required"


def test_unknown_bot_key(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "enabled: true", "enabled: true\nmood: happy")
    assert str(load_error(workspace)).startswith("bots/matcher.md: mood: unknown key")


def test_bad_responsibility_and_backend(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "responsibility: rank", "responsibility: chat")
    edit(workspace, "bots/writer.md", "backend: null", "backend: cloud")
    err = load_error(workspace)
    lines = "\n".join(err.lines)
    assert "bots/matcher.md: responsibility: must be one of rank, write, triage, review, map" in lines
    assert "bots/writer.md: backend: must be one of api, claude-code, fake, replay, or null" in lines


def test_each_bot_error_is_reported(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "effort: low", "effort: x1")
    edit(workspace, "bots/writer.md", "effort: low", "effort: x2")
    err = load_error(workspace)
    assert len(err.lines) == 2
    assert err.lines[0].startswith("bots/matcher.md: effort")  # sorted by file name
    assert err.lines[1].startswith("bots/writer.md: effort")


def test_effort_when_large_needs_a_threshold(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "large_input_items: 4\n", "")
    assert "large_input_items: required when effort_when_large is set" in str(load_error(workspace))


def test_wrong_value_types_read_plainly(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "max_tokens: 16000", "max_tokens: lots")
    edit(workspace, "bots/writer.md", "enabled: true", "enabled: sometimes")
    lines = "\n".join(load_error(workspace).lines)
    assert "bots/matcher.md: max_tokens: must be a whole number" in lines
    assert "bots/writer.md: enabled: must be true or false" in lines


def test_skill_folder_must_exist_and_hold_a_skill_file(workspace: Path) -> None:
    edit(workspace, "bots/writer.md", "skills: [skills/drive-cars]", "skills: [skills/nope]")
    assert str(load_error(workspace)) == "bots/writer.md: skills[0]: skill folder 'skills/nope' not found"
    (workspace / "skills" / "empty").mkdir()
    edit(workspace, "bots/writer.md", "skills: [skills/nope]", "skills: [skills/empty]")
    assert str(load_error(workspace)) == "bots/writer.md: skills[0]: skill folder 'skills/empty' has no SKILL.md"


def test_extra_skill_is_loaded(workspace: Path) -> None:
    extra = workspace / "skills" / "extra"
    extra.mkdir()
    (extra / "SKILL.md").write_text("# Extra\n", encoding="utf-8")
    edit(workspace, "bots/writer.md", "skills: [skills/drive-cars]", "skills: [skills/drive-cars, skills/extra/]")
    loaded = load_config(workspace)
    assert loaded.skill_texts["skills/extra"] == "# Extra\n"
    assert loaded.bots["writer"].meta.skills == ["skills/drive-cars", "skills/extra"]


# -- drivecars.yaml -----------------------------------------------------------------------------------------


def test_paths_must_stay_inside_the_workspace(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "state: state/drivecars.db", "state: C:/elsewhere/db")
    assert "paths.state: must be a relative path inside the workspace" in str(load_error(workspace))
    edit(workspace, DRIVECARS, "state: C:/elsewhere/db", "state: ../up/db")
    assert "paths.state: must be a relative path" in str(load_error(workspace))


@pytest.mark.parametrize("host", ["0.0.0.0", "localhost", "'::1'", "192.168.1.20", "example.com", "''"])
def test_dashboard_must_stay_local(workspace: Path, host: str) -> None:
    # the server binds 127.0.0.1 whatever is written here, so any other value would be a setting that changes nothing: refused
    edit(workspace, DRIVECARS, "host: 127.0.0.1", f"host: {host}")
    assert "config/drivecars.yaml: dashboard.host: must be one of 127.0.0.1" in load_error(workspace).lines


def test_dashboard_host_127_0_0_1_loads(workspace: Path) -> None:
    assert load_config(workspace).app.dashboard.host == "127.0.0.1"


def test_enum_settings_list_their_values(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "on_llm_failure: fallback ", "on_llm_failure: shrug ")
    edit(workspace, DRIVECARS, "level: normal", "level: loud")
    lines = "\n".join(load_error(workspace).lines)
    assert "config/drivecars.yaml: on_llm_failure: must be one of fallback, abort" in lines
    assert "config/drivecars.yaml: console.level: must be one of quiet, normal, verbose, debug" in lines


def test_backend_values(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "backend: api ", "backend: cloud ")
    assert "config/drivecars.yaml: backend: must be one of api, claude-code, fake, replay" in str(load_error(workspace))


def test_eval_thresholds_name_the_bad_responsibility(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "triage: 0.95", "triaje: 0.95")
    assert "evals.thresholds.triaje: must be one of rank, write, triage, review, map" in str(load_error(workspace))


def test_price_must_be_a_number(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "input: 4.00", "input: free")
    assert "prices_usd_per_mtok.claude-opus-5-5.input: must be a number" in str(load_error(workspace))


# -- yaml and file problems ---------------------------------------------------------------------------------


def test_missing_file(workspace: Path) -> None:
    (workspace / PACK).unlink()
    assert str(load_error(workspace)) == "config/pack.yaml: file not found"


def test_invalid_yaml_names_the_line(workspace: Path) -> None:
    edit(workspace, PACK, "name: drive-cars", "name: [drive-cars")
    message = str(load_error(workspace))
    assert message.startswith("config/pack.yaml: line ")
    assert "invalid YAML" in message


def test_duplicate_key_is_refused(workspace: Path) -> None:
    edit(workspace, PACK, "title: Drive Cars", "title: Drive Cars\ntitle: Other")
    assert "duplicate key 'title'" in str(load_error(workspace))


def test_yaml_error_inside_the_rules_block_points_at_the_file_line(workspace: Path) -> None:
    edit(workspace, SKILL, "  size: 5", "  size: [5")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: line ")
    line = int(re.search(r"line (\d+)", message).group(1))  # type: ignore[union-attr]
    file_lines = (workspace / SKILL).read_text(encoding="utf-8").split("\n")
    assert "size" in file_lines[line - 2] or "size" in file_lines[line - 1] or "default_order" in file_lines[line - 1]


def test_empty_file_and_wrong_top_level(workspace: Path) -> None:
    (workspace / PACK).write_text("", encoding="utf-8")
    assert str(load_error(workspace)) == "config/pack.yaml: file is empty"
    (workspace / PACK).write_text("- a\n- b\n", encoding="utf-8")
    assert str(load_error(workspace)).startswith("config/pack.yaml: must be a mapping")


def test_two_rules_blocks_are_refused(workspace: Path) -> None:
    path = workspace / SKILL
    text = path.read_text(encoding="utf-8")
    path.write_text(text + "\n```yaml drivecars-rules\nversion: 1\n```\n", encoding="utf-8")
    assert "found more than once" in str(load_error(workspace))


def test_bom_and_crlf_files_load(workspace: Path) -> None:
    for rel in (DRIVECARS, PACK, SKILL, "bots/writer.md"):
        path = workspace / rel
        text = path.read_text(encoding="utf-8")
        path.write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))
    loaded = load_config(workspace)
    assert loaded.warnings == []
    assert loaded.bots["writer"].body.startswith("You write for Drive Cars")


def test_rules_hash_is_the_same_for_crlf(workspace: Path) -> None:
    first = load_config(workspace).rules_hash
    path = workspace / SKILL
    path.write_bytes(path.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
    assert load_config(workspace).rules_hash == first


# -- pack.yaml ----------------------------------------------------------------------------------------------


def test_enum_field_needs_values(workspace: Path) -> None:
    edit(workspace, PACK, ", values: [dealer, private, wholesale, unknown]", "")
    assert "item_fields.seller_type: an enum field needs a values list" in str(load_error(workspace))


def test_unknown_display_format(workspace: Path) -> None:
    edit(workspace, PACK, "label: odometer, format: km}", "label: odometer, format: miles}")
    message = str(load_error(workspace))
    assert message.startswith("config/pack.yaml: item_fields.km.format: unknown display format 'miles'")


def test_item_title_placeholders_must_be_item_fields(workspace: Path) -> None:
    edit(workspace, PACK, '"{year} {make} {model} {variant}"', '"{year} {colour}"')
    assert "display.item_title: unknown placeholder '{colour}'" in str(load_error(workspace))


def test_text_field_cannot_also_be_an_item_field(workspace: Path) -> None:
    edit(workspace, PACK, "text_fields: [title, notes]", "text_fields: [title, notes, city]")
    assert "text_fields[2]: 'city' is also an item field" in str(load_error(workspace))


# -- sources.yaml -------------------------------------------------------------------------------------------


def test_mapping_key_must_be_an_item_field_or_composite(workspace: Path) -> None:
    edit(workspace, SOURCES, "      km:          {column: odometer,", "      kilometres:  {column: odometer,")
    message = str(load_error(workspace))
    assert message.startswith("config/sources.yaml: listing_sources.source_a.fields.kilometres: unknown field")
    assert "vehicle, location" in message


def test_mapping_needs_exactly_one_source_of_values(workspace: Path) -> None:
    edit(workspace, SOURCES, "{column: odometer,    parse: km}", "{parse: km}")
    message = str(load_error(workspace))
    assert message == (
        "config/sources.yaml: listing_sources.source_a.fields.km: needs exactly one of column, columns or value"
    )
    edit(workspace, SOURCES, "{parse: km}", "{column: odometer, value: 5, parse: km}")
    assert "fields.km: needs exactly one of column, columns or value" in str(load_error(workspace))


def test_id_needs_exactly_one_of_column_or_template(workspace: Path) -> None:
    edit(workspace, SOURCES, 'id: {template: "D-{plate}"}', 'id: {column: plate, template: "D-{plate}"}')
    message = str(load_error(workspace))
    assert message.startswith("config/sources.yaml: listing_sources.source_d.id: needs exactly one of column or template")
    edit(workspace, SOURCES, 'id: {column: plate, template: "D-{plate}"}', "id: {}")
    assert "listing_sources.source_d.id: needs exactly one of column or template" in str(load_error(workspace))


def test_composite_mappings_need_their_parser(workspace: Path) -> None:
    edit(workspace, SOURCES, "vehicle:     {column: title,       parse: catalog_text}", "vehicle:     {column: title,       parse: text}")
    assert "source_a.fields.vehicle.parse: must be catalog_text" in str(load_error(workspace))


def test_composite_parser_only_on_its_own_key(workspace: Path) -> None:
    edit(workspace, SOURCES, "{column: odometer,    parse: km}", "{column: odometer,    parse: location}")
    assert "source_a.fields.km.parse: location only works on the 'location' mapping" in str(load_error(workspace))


def test_fixed_enum_value_must_be_allowed(workspace: Path) -> None:
    edit(workspace, SOURCES, "seller_type: {value: private}", "seller_type: {value: corporate}")
    message = str(load_error(workspace))
    assert "source_b.fields.seller_type.value: 'corporate' is not one of dealer, private, wholesale, unknown" in message


def test_text_mapping_must_name_a_text_field(workspace: Path) -> None:
    edit(workspace, SOURCES, "text: {title: title, notes: notes}", "text: {title: title, remarks: notes}")
    assert "source_a.text.remarks: unknown text field 'remarks'" in str(load_error(workspace))


def test_source_codes_must_be_unique(workspace: Path) -> None:
    edit(workspace, SOURCES, "code: B", "code: A")
    assert "source_b.code: 'A' is already used by source_a" in str(load_error(workspace))


def test_alias_and_criteria_keys_must_be_known_fields(workspace: Path) -> None:
    edit(workspace, SOURCES, "km: [odometer", "kms: [odometer")
    edit(workspace, SOURCES, "budget: budget\n", "colour: budget\n")
    lines = "\n".join(load_error(workspace).lines)
    assert "config/sources.yaml: aliases.kms: unknown item field 'kms'" in lines
    assert "events.columns.criteria.colour: unknown request field 'colour'" in lines


def test_regex_parse_pattern_needs_exactly_one_named_group(workspace: Path) -> None:
    edit(workspace, SOURCES, "{column: odometer,    parse: km}", "{column: odometer,    parse: regex, type: number, pattern: '(\\d+)'}")
    assert "source_a.fields.km.pattern: needs exactly one named group" in str(load_error(workspace))
    edit(workspace, SOURCES, "pattern: '(\\d+)'}", "pattern: '(?P<km>\\d+)'}")
    load_config(workspace)


def test_new_listing_pattern_needs_its_named_group(workspace: Path) -> None:
    edit(workspace, SOURCES, "(?P<rego>[A-Za-z0-9]+)", "(?P<plate>[A-Za-z0-9]+)")
    assert "changes.new_listing_patterns.rego: must contain a named group (?P<rego>...)" in str(load_error(workspace))


def test_dnc_columns_must_name_the_merge_key(workspace: Path) -> None:
    edit(workspace, SOURCES, "columns: {rego: rego, note: seller_note", "columns: {plate: rego, note: seller_note")
    lines = "\n".join(load_error(workspace).lines)
    assert "config/sources.yaml: dnc.columns: must map the merge key 'rego'" in lines
    assert "dnc.columns.plate: unknown key" in lines


# -- the rules block ----------------------------------------------------------------------------------------


def test_unknown_check_type(workspace: Path) -> None:
    edit(workspace, SKILL, "type: max_age", "type: min_age")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: checks.stale.type: must be one of equals, all_tokens_in")


def test_unknown_key_inside_a_check(workspace: Path) -> None:
    edit(workspace, SKILL, "    max_days: 30", "    max_days: 30\n    days: 31")
    assert "checks.stale.days: unknown key" in str(load_error(workspace))


def test_check_field_types_are_compared(workspace: Path) -> None:
    edit(workspace, SKILL, "item: listed", "item: city")
    assert "checks.stale.item: 'city' is a text field, but a max_age check needs a date" in str(load_error(workspace))


def test_duplicate_check_ids(workspace: Path) -> None:
    edit(workspace, SKILL, "- id: wovr", "- id: sold")
    assert "checks: duplicate id 'sold'" in str(load_error(workspace))


def test_flag_field_must_exist(workspace: Path) -> None:
    edit(workspace, SKILL, "fields: [title, notes, city]", "fields: [title, notes, colour]")
    assert "flags.prompt_injection.fields: unknown item field 'colour'" in str(load_error(workspace))


def test_default_order_key_must_exist(workspace: Path) -> None:
    edit(workspace, SKILL, "{field: km}", "{field: kilometres}")
    assert "shortlist.default_order[2].field: unknown item field 'kilometres'" in str(load_error(workspace))


def test_default_order_rejects_other_strings(workspace: Path) -> None:
    edit(workspace, SKILL, "    - stated_need\n", "    - year\n")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: shortlist.default_order: 'year' is not valid here")


def test_default_order_rejects_numbers(workspace: Path) -> None:
    edit(workspace, SKILL, "    - stated_need\n", "    - 5\n")
    assert str(load_error(workspace)).endswith("shortlist.default_order[0]: must be text")


def test_default_order_mapping_typo(workspace: Path) -> None:
    edit(workspace, SKILL, "{field: km}", "{feild: km}")
    lines = "\n".join(load_error(workspace).lines)
    assert "shortlist.default_order[2].feild: unknown key; did you mean 'field'?" in lines
    assert "shortlist.default_order[2].field: is required" in lines


def test_stated_need_needs_a_question_template(workspace: Path) -> None:
    edit(workspace, SKILL, "ask: towbar", "ask: sunroof")
    assert "shortlist.stated_needs.towbar.ask: no template 'sunroof_ask'" in str(load_error(workspace))


def test_stated_need_pattern_must_compile(workspace: Path) -> None:
    edit(workspace, SKILL, "request_pattern: '\\btow ?bar\\b'", "request_pattern: 'tow(bar'")
    assert "stated_needs.towbar.request_pattern: invalid regex 'tow(bar'" in str(load_error(workspace))


def test_draft_must_name_fields_must_exist(workspace: Path) -> None:
    edit(workspace, SKILL, "must_name: [year, make, model, id, rego]", "must_name: [year, make, colour, id, rego]")
    assert "drafts.seller_enquiry.must_name: unknown item field 'colour'" in str(load_error(workspace))


def test_draft_forbidden_group_must_exist(workspace: Path) -> None:
    edit(workspace, SKILL, "forbidden: [weekly_repayments, payment_details, links, contact_details, pressure]", "forbidden: [weekly_repayments, gossip]")
    assert "drafts.seller_enquiry.forbidden: unknown pattern group 'gossip'" in str(load_error(workspace))


def test_draft_must_not_include_values(workspace: Path) -> None:
    edit(workspace, SKILL, "must_not_include: [customer_name, budget_figure]", "must_not_include: [customer_name, shoe_size]")
    message = str(load_error(workspace))
    assert message.endswith("drafts.seller_enquiry.must_not_include[1]: must be one of customer_name, budget_figure")


def test_pattern_group_regex_must_compile(workspace: Path) -> None:
    edit(workspace, SKILL, "pressure: ['\\bbest deal\\b'", "pressure: ['[unclosed'")
    assert "patterns.pressure[0]: invalid regex '[unclosed'" in str(load_error(workspace))


def test_reply_pattern_must_compile(workspace: Path) -> None:
    edit(workspace, SKILL, "'\\bunsubscribe\\b'", "'(unsubscribe'")
    assert "replies.intents.stop.patterns[1]: invalid regex '(unsubscribe'" in str(load_error(workspace))


def test_stop_must_stay_a_union(workspace: Path) -> None:
    edit(workspace, SKILL, "action: dnc_and_handoff\n      combine: union", "action: dnc_and_handoff\n      combine: bot_decides")
    message = str(load_error(workspace))
    assert message.endswith("replies.intents.stop.combine: must be union (a bot can never remove a stop)")


def test_stop_needs_patterns(workspace: Path) -> None:
    path = workspace / SKILL
    text = path.read_text(encoding="utf-8")
    start = text.index("      patterns: ['\\bstop\\b'")
    end = text.index("\n", start)
    path.write_text(text[:start] + "      patterns: []" + text[end:], encoding="utf-8")
    message = str(load_error(workspace))
    assert message.endswith("replies.intents.stop.patterns: needs at least one pattern (code must catch a stop without the bot)")


def test_merge_and_contact_fields(workspace: Path) -> None:
    edit(workspace, SKILL, "  key: rego ", "  key: plate ")
    edit(workspace, SKILL, "identity: [seller_phone,", "identity: [phone,")
    edit(workspace, SKILL, "unit_level: [sold, wovr]", "unit_level: [sold, state]")
    lines = "\n".join(load_error(workspace).lines)
    assert "merge.key: unknown item field 'plate'" in lines
    assert "contacts.identity[0]: unknown item field 'phone'" in lines
    assert "merge.unit_level[1]: check 'state' must have scope: unit" in lines


def test_required_criteria_must_be_readable(workspace: Path) -> None:
    edit(workspace, SKILL, "required: [make, model, budget]", "required: [make, model, colour]")
    assert "criteria.required[2]: unknown request field 'colour'" in str(load_error(workspace))
    edit(workspace, SKILL, "required: [make, model, colour]", "required: [make, model, variant_keywords]")
    edit(workspace, SOURCES, "      variant_keywords: variant_keywords\n", "")
    assert "criteria.required[2]: 'variant_keywords' is not mapped in config/sources.yaml" in str(load_error(workspace))


def test_events_and_replies_keys(workspace: Path) -> None:
    edit(workspace, SKILL, "dedupe_key: event_id", "dedupe_key: id")
    edit(workspace, SKILL, "order_by: received_at", "order_by: sent_at")
    lines = "\n".join(load_error(workspace).lines)
    assert "events.dedupe_key: unknown events column 'id'" in lines
    assert "replies.order_by: unknown replies column 'sent_at'" in lines


def test_missing_template(workspace: Path) -> None:
    edit(workspace, SKILL, '  price_ask: " What price are you asking?"\n', "")
    assert "templates.price_ask: is required" in str(load_error(workspace))


def test_template_braces_must_balance(workspace: Path) -> None:
    edit(workspace, SKILL, 'intro_owner: "Hi, this is {owner} from Drive Cars."', 'intro_owner: "Hi, {owner from Drive Cars."')
    assert "templates.intro_owner: invalid template" in str(load_error(workspace))


def test_rules_version(workspace: Path) -> None:
    edit(workspace, SKILL, "version: 1", "version: 2")
    assert str(load_error(workspace)).startswith("skills/drive-cars/SKILL.md: version: must be one of 1")


def test_several_cross_check_problems_arrive_together(workspace: Path) -> None:
    edit(workspace, SKILL, "item: price\n    limit: budget", "item: colour\n    limit: budget")
    edit(workspace, DRIVECARS, "rank: matcher", "rank: nobody")
    err = load_error(workspace)
    assert len(err.lines) == 2
    assert any("checks.budget.item" in line for line in err.lines)
    assert any("pipeline.rank" in line for line in err.lines)


def test_load_config_does_not_depend_on_the_current_folder(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    assert load_config(workspace).warnings == []


def test_shipped_bots_ask_for_server_fallback_only_on_models_that_support_it(workspace: Path) -> None:
    bots = load_config(workspace).bots
    assert {name: bot.meta.server_fallback for name, bot in bots.items()} == {
        "matcher": True,  # Opus 5.5
        "writer": True,  # Opus 5.5
        "mapper": True,  # Sonnet 5.5
        "triage": False,  # Haiku 5.5 has none
        "tone_check": False,  # Haiku 5.5 has none
    }
    assert load_config(workspace).warnings == []


def test_server_fallback_on_a_model_without_it_warns_once_per_bot(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "model: claude-opus-5-5", "model: claude-haiku-5-5")
    loaded = load_config(workspace)  # a warning, not an error
    (warning,) = loaded.warnings
    assert warning.startswith("bots/matcher.md: server_fallback: claude-haiku-5-5 does not support server-side fallback")
    assert warning.endswith("set server_fallback: false to silence this")
    edit(workspace, "bots/writer.md", "model: claude-opus-5-5", "model: claude-haiku-5-5")
    assert len(load_config(workspace).warnings) == 2  # one per bot


def test_a_bot_that_leaves_server_fallback_out_gets_true_and_the_same_warning(workspace: Path) -> None:
    edit(workspace, "bots/tone_check.md", "server_fallback: false\n", "")
    assert load_config(workspace).warnings == []  # tone_check is switched off, so it is not checked
    edit(workspace, "bots/tone_check.md", "enabled: false", "enabled: true")
    loaded = load_config(workspace)
    assert loaded.bots["tone_check"].meta.server_fallback is True
    assert [w for w in loaded.warnings if w.startswith("bots/tone_check.md: server_fallback:")] != []


def test_server_fallback_off_or_on_a_supported_model_does_not_warn(workspace: Path) -> None:
    edit(workspace, "bots/matcher.md", "model: claude-opus-5-5", "model: claude-haiku-5-5")
    edit(workspace, "bots/matcher.md", "server_fallback: true", "server_fallback: false")
    edit(workspace, "bots/writer.md", "model: claude-opus-5-5", "model: claude-sonnet-5-5")
    assert load_config(workspace).warnings == []


def test_doctor_prints_the_server_fallback_warning(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, "bots/matcher.md", "model: claude-opus-5-5", "model: claude-haiku-5-5")
    code, out, _err = run_cli("doctor", "--backend", "fake")
    assert code == 0 and out.splitlines()[0] == "config: OK"
    assert "warning: bots/matcher.md: server_fallback: claude-haiku-5-5" in out


def test_a_cost_cap_below_the_worst_single_call_warns(workspace: Path) -> None:
    # matcher and writer: 16000 max_tokens at $20 per million output tokens = $0.32
    edit(workspace, DRIVECARS, "max_cost_usd_per_run: 2.00", "max_cost_usd_per_run: 0.30")
    (warning,) = load_config(workspace).warnings
    assert "limits.max_cost_usd_per_run: $0.30 is below the worst single-call cost $0.32" in warning
    assert "claude-opus-5-5" in warning and "refused before it runs" in warning


def test_the_day_cap_is_checked_too_and_a_cap_that_fits_is_quiet(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "max_cost_usd_per_day: 5.00", "max_cost_usd_per_day: 0.10")
    (warning,) = load_config(workspace).warnings
    assert "limits.max_cost_usd_per_day: $0.10 is below" in warning
    edit(workspace, DRIVECARS, "max_cost_usd_per_day: 0.10", "max_cost_usd_per_day: 0.32")
    edit(workspace, DRIVECARS, "max_cost_usd_per_run: 2.00", "max_cost_usd_per_run: 0.33")
    assert load_config(workspace).warnings == []


def test_the_worst_call_counts_escalation_and_fallback_models_and_skips_disabled_bots(workspace: Path) -> None:
    unused = MINIMAL_BOT.replace("claude-haiku-5-5", "claude-opus-5-5").replace("max_tokens: 2000", "max_tokens: 100000")
    (workspace / "bots" / "unused.md").write_text(unused.replace("name: compliance", "name: unused").replace("enabled: true", "enabled: false"), encoding="utf-8")
    edit(workspace, "bots/writer.md", "max_tokens: 16000", "max_tokens: 1000")
    edit(workspace, "bots/matcher.md", "max_tokens: 16000", "max_tokens: 1000")
    edit(workspace, DRIVECARS, "max_cost_usd_per_run: 2.00", "max_cost_usd_per_run: 0.15")
    # mapper escalates to Opus: 8000 tokens at $20 per million = $0.16
    (warning,) = load_config(workspace).warnings
    assert "$0.16" in warning and "bot 'mapper' on claude-opus-5-5" in warning


def test_doctor_prints_the_cost_cap_warning(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, DRIVECARS, "max_cost_usd_per_run: 2.00", "max_cost_usd_per_run: 0.30")
    code, out, _err = run_cli("doctor", "--backend", "fake")
    assert code == 0 and "warning: config/drivecars.yaml: limits.max_cost_usd_per_run" in out


def test_the_fallback_target_models_are_priced_from_the_docs(workspace: Path) -> None:
    prices = load_config(workspace).app.prices_usd_per_mtok
    for model in ("claude-opus-5", "claude-opus-4-8"):
        assert (prices[model].input, prices[model].output) == (5.0, 25.0)
    assert (prices["claude-sonnet-5"].input, prices["claude-sonnet-5"].output) == (2.0, 10.0)


# -- JSON Schemas -------------------------------------------------------------------------------------------


def test_committed_schemas_are_current() -> None:
    """If a model changes, re-run `python -m drivecars config schema` and commit the files."""
    for name, model in SCHEMA_MODELS.items():
        committed = (REPO_ROOT / "config" / "schemas" / name).read_text(encoding="utf-8")
        assert committed == schema_text(model), f"config/schemas/{name} is stale"


def test_config_schema_command_writes_three_files(workspace: Path, run_cli: RunCli) -> None:
    for old in (workspace / "config" / "schemas").glob("*.json"):
        old.unlink()
    code, out, _err = run_cli("config", "schema")
    assert code == 0
    for name in ("drivecars.schema.json", "pack.schema.json", "sources.schema.json"):
        assert f"wrote config/schemas/{name}" in out
        text = (workspace / "config" / "schemas" / name).read_text(encoding="utf-8")
        assert text.startswith("{") and '"additionalProperties": false' in text
    assert (workspace / "config" / "schemas" / "pack.schema.json").read_text(encoding="utf-8") == schema_text(
        SCHEMA_MODELS["pack.schema.json"]
    )


def test_config_without_an_action_prints_usage(run_cli: RunCli) -> None:
    code, _out, err = run_cli("config")
    assert code == 64
    assert "config schema" in err


def test_yaml_files_point_at_the_schema_files() -> None:
    for rel, schema in ((DRIVECARS, "drivecars"), (PACK, "pack"), (SOURCES, "sources")):
        first = (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[0]
        assert first.endswith(f"./schemas/{schema}.schema.json")
        assert (REPO_ROOT / "config" / "schemas" / f"{schema}.schema.json").is_file()


# -- doctor -------------------------------------------------------------------------------------------------


def test_doctor_ok_on_the_shipped_pack(run_cli: RunCli) -> None:
    code, out, err = run_cli("doctor", "--backend", "fake")
    assert code == 0
    assert out.strip() == "config: OK"
    assert err == ""


def test_doctor_exits_3_for_a_model_with_no_price(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, "bots/matcher.md", "model: claude-opus-5-5", "model: claude-opus-9")
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert out.splitlines()[0] == "config: FAILED"
    assert "bots/matcher.md: model: claude-opus-9 has no price" in out
    assert "prices_usd_per_mtok" in out


def test_doctor_exits_3_on_a_broken_pack(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, DRIVECARS, "rank: matcher", "rank: nobody")
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert "config: FAILED" in out
    assert "config/drivecars.yaml: pipeline.rank: unknown bot 'nobody'" in out


def test_doctor_lists_every_problem(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, "bots/matcher.md", "effort: low", "effort: x1")
    edit(workspace, PACK, "title: Drive Cars", "titel: Drive Cars")
    edit(workspace, "bots/writer.md", "effort: low", "effort: huge")
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert "config/pack.yaml: titel: unknown key" in out
    assert "bots/matcher.md: effort" in out and "bots/writer.md: effort" in out


def test_doctor_uses_the_current_folder_without_root(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from drivecars.cli import main

    assert main(["doctor", "--backend", "fake"]) == 0  # the fixture changes into the workspace; doctor checks the backend
    assert capsys.readouterr().out.strip() == "config: OK"


def test_doctor_in_a_folder_with_no_pack(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from drivecars.cli import main

    assert main(["--root", str(tmp_path), "doctor"]) == 3
    assert "config/drivecars.yaml: file not found" in capsys.readouterr().out


def test_no_command_is_a_stub_any_more() -> None:
    # every command has a handler: none is a stub
    from drivecars import cli

    assert set(cli.COMMANDS) == set(cli.IMPLEMENTED) == set(cli._HANDLERS)


# -- more config checks -----------------------------------------------------------------------------------------

ANCHOR_A = "    format: csv\n    id: {column: ad_id}"  # source_a's format line
ADD_CHECK = "  - id: stale\n"  # new checks are inserted before this one


def add_check(workspace: Path, text: str) -> None:
    edit(workspace, SKILL, ADD_CHECK, text + ADD_CHECK)


def checks_by_id(workspace: Path) -> dict[str, Any]:
    return {c.id: c for c in load_config(workspace).rules.checks}


def test_status_check_must_name_a_known_status(workspace: Path) -> None:
    assert cfg.ITEM_STATUSES == ("active", "sold")
    edit(workspace, SKILL, "status: sold\n    scope: unit", "status: sould\n    scope: unit")
    assert str(load_error(workspace)).endswith("checks.sold.status: must be one of active, sold")


def test_in_set_values_must_belong_to_an_enum_field(workspace: Path) -> None:
    edit(workspace, SKILL, "item: seller_type\n    allowed: []", "item: seller_type\n    allowed: [dealr]")
    message = str(load_error(workspace))
    assert message.endswith("checks.seller_type.allowed[0]: 'dealr' is not one of dealer, private, wholesale, unknown")
    edit(workspace, SKILL, "allowed: [dealr]", "allowed: [dealer, private]")
    assert checks_by_id(workspace)["seller_type"].allowed == ["dealer", "private"]


def test_in_set_values_are_converted_to_the_field_type(workspace: Path) -> None:
    add_check(workspace, "  - id: newish\n    type: in_set\n    item: year\n    allowed: [2021, '2022']\n")
    add_check(workspace, "  - id: postcode\n    type: in_set\n    item: city\n    allowed: [4000, Brisbane]\n")
    checks = checks_by_id(workspace)
    assert checks["newish"].allowed == [2021, 2022]
    assert checks["postcode"].allowed == ["4000", "Brisbane"]
    edit(workspace, SKILL, "allowed: [2021, '2022']", "allowed: [abc]")
    assert str(load_error(workspace)).endswith("checks.newish.allowed[0]: 'abc' is not a whole number")


def test_in_set_values_for_a_date_field_must_be_dates(workspace: Path) -> None:
    add_check(workspace, "  - id: when\n    type: in_set\n    item: listed\n    allowed: [2026-12-20, '2026-12-21']\n")
    assert checks_by_id(workspace)["when"].allowed == ["2026-12-20", "2026-12-21"]
    edit(workspace, SKILL, "allowed: [2026-12-20, '2026-12-21']", "allowed: [yesterday]")
    assert "checks.when.allowed[0]: 'yesterday' is not a date (use YYYY-MM-DD)" in str(load_error(workspace))


def test_if_missing_is_one_of_the_engine_choices(workspace: Path) -> None:
    assert cfg.IF_MISSING == ("fail", "pass", "price_not_listed")
    edit(workspace, SKILL, "limit: max_km\n    if_missing: fail", "limit: max_km\n    if_missing: fial")
    assert str(load_error(workspace)).endswith("checks.km.if_missing: must be one of fail, pass, price_not_listed")
    edit(workspace, SKILL, "if_missing: fial", "if_missing: pass")
    assert checks_by_id(workspace)["km"].if_missing == "pass"


def test_price_not_listed_needs_a_money_field(workspace: Path) -> None:
    edit(workspace, SKILL, "limit: max_km\n    if_missing: fail", "limit: max_km\n    if_missing: price_not_listed")
    message = str(load_error(workspace))
    assert message.endswith("checks.km.if_missing: price_not_listed only applies to a money field, but 'km' is a number field")


def test_an_enquiry_template_that_states_instead_of_asking_fails_to_load(workspace: Path, run_cli: Any) -> None:
    edit(workspace, SKILL, "Is it still available?{price_ask}", "The car is still available.{price_ask}")
    message = str(load_error(workspace))
    assert "templates.seller_enquiry" in message and "ask_available" in message, message
    code, out, err = run_cli("doctor", "--backend", "fake")
    assert code == 3 and "templates.seller_enquiry" in out + err and "ask_available" in out + err


def test_an_ask_template_must_ask_its_own_question(workspace: Path) -> None:
    edit(workspace, SKILL, ' Does it have a towbar fitted?"', ' Is there anything else fitted?"')
    message = str(load_error(workspace))
    assert "templates.towbar_ask" in message and "ask_towbar" in message, message


def test_every_draft_template_is_checked_like_a_draft_at_load(workspace: Path) -> None:
    edit(workspace, SKILL, "Top pick: {top_title}", "Top pick, call 0412 345 678: {top_title}")
    message = str(load_error(workspace))
    assert "templates.note_summary" in message and "contact_details" in message, message


@pytest.mark.parametrize(
    ("group", "key"),
    [
        ("ask_available", "drafts.seller_enquiry.must_ask"),
        ("ask_condition", "drafts.seller_enquiry.must_ask"),
        ("ask_price", "patterns"),
        ("ask_towbar", "shortlist.stated_needs.towbar.ask"),
    ],
)
def test_every_ask_an_enquiry_must_make_needs_its_pattern_group(workspace: Path, group: str, key: str) -> None:
    text = (workspace / SKILL).read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if line.startswith(f"  {group}: "))
    edit(workspace, SKILL, line + "\n", "")
    message = str(load_error(workspace))
    assert f"{key}: " in message and f"'{group}'" in message, message


@pytest.mark.parametrize(
    ("old", "new", "key", "placeholder"),
    [
        ("Thanks, {signer}", "Thanks, {signr}", "templates.seller_enquiry", "{signr}"),
        ("{said}. {needs}", "{said}. {need}", "templates.handoff_summary", "{need}"),
        ('"{owner}, Drive Cars"', '"{ownr}, Drive Cars"', "routing.owner_signer", "{ownr}"),
        ("admin_signer: The Drive Cars team", "admin_signer: The {owner} team", "routing.admin_signer", "{owner}"),
        ("Thanks, {signer}", "Thanks, {signer} {budget}", "templates.seller_enquiry", "{budget}"),  # a request field
        ("{owner} from Drive Cars", "{owner.__class__} from Drive Cars", "templates.intro_owner", "{owner.__class__}"),
        ("Hi, this is {owner}", "Hi, this is {} and {owner}", "templates.intro_owner", "{}"),
        (' Does it have a towbar fitted?"', ' Does it have a {bogus} fitted?"', "templates.towbar_ask", "{bogus}"),
        ("Top pick: {top_title}", "Top pick: {top_name}", "templates.note_summary", "{top_name}"),
    ],
)
def test_template_placeholders_must_be_supplied_by_the_engine(
    workspace: Path, old: str, new: str, key: str, placeholder: str
) -> None:
    edit(workspace, SKILL, old, new)
    message = str(load_error(workspace))
    assert f"skills/drive-cars/SKILL.md: {key}: unknown placeholder '{placeholder}'" in message


def test_template_table_covers_every_required_template() -> None:
    assert set(cfg.REQUIRED_TEMPLATES) <= set(cfg.TEMPLATE_VARS)
    assert {"routing.owner_signer", "routing.admin_signer"} <= set(cfg.TEMPLATE_VARS)
    assert cfg.TEMPLATE_VARS["seller_enquiry"].item and not cfg.TEMPLATE_VARS["seller_enquiry"].request
    assert cfg.TEMPLATE_VARS["criteria_request"].request


def test_request_and_item_fields_are_allowed_where_the_template_has_them(workspace: Path) -> None:
    edit(workspace, SKILL, "Top pick: {top_title}", "Top pick: {top_title} for up to {budget}")
    edit(workspace, SKILL, "{item_title} (listing {id}", "{item_title} in {city} (listing {id}")
    assert load_config(workspace).warnings == []


def test_unknown_template_name(workspace: Path) -> None:
    edit(workspace, SKILL, '  price_ask: " What price are you asking?"', '  price_ask: " What price are you asking?"\n  price_aks: "x"')
    assert "templates.price_aks: unknown template" in str(load_error(workspace))


@pytest.mark.parametrize(
    ("extra", "bad"),
    [
        ("table: listings\n    sheet: S1\n    query: select 1\n    records_path: a.b", "table, sheet, query, records_path"),
        ("delimiter: ';;'", ""),
    ],
)
def test_csv_source_keys(workspace: Path, extra: str, bad: str) -> None:
    edit(workspace, SOURCES, ANCHOR_A, f"    format: csv\n    {extra}\n    id: {{column: ad_id}}")
    message = str(load_error(workspace))
    assert message.startswith("config/sources.yaml: listing_sources.source_a")
    if bad:
        assert f"format csv does not use {bad}" in message


@pytest.mark.parametrize(
    ("fmt", "extra", "problem"),
    [
        ("sqlite", "", "needs exactly one of table or query"),
        ("sqlite", "table: t\n    query: select 1", "needs exactly one of table or query"),
        ("sqlite", "table: t\n    sheet: S1", "format sqlite does not use sheet"),
        ("json", "delimiter: ';'", "format json does not use delimiter"),
        ("jsonl", "records_path: a.b", "format jsonl does not use records_path"),
        ("xlsx", "table: t", "format xlsx does not use table"),
        ("tsv", "delimiter: ','", "delimiter must be a tab for a tsv file"),
    ],
)
def test_source_keys_must_fit_the_format(workspace: Path, fmt: str, extra: str, problem: str) -> None:
    line = f"\n    {extra}" if extra else ""
    edit(workspace, SOURCES, ANCHOR_A, f"    format: {fmt}{line}\n    id: {{column: ad_id}}")
    assert problem in str(load_error(workspace))


@pytest.mark.parametrize(
    ("fmt", "extra"),
    [
        ("csv", "delimiter: ';'"),
        ("tsv", "delimiter: \"\\t\""),
        ("json", "records_path: data.items"),
        ("jsonl", ""),
        ("xlsx", "sheet: Listings"),
        ("sqlite", "table: listings"),
        ("sqlite", "query: select * from listings"),
    ],
)
def test_source_keys_that_fit_the_format_load(workspace: Path, fmt: str, extra: str) -> None:
    line = f"\n    {extra}" if extra else ""
    edit(workspace, SOURCES, ANCHOR_A, f"    format: {fmt}{line}\n    id: {{column: ad_id}}")
    assert load_config(workspace).sources.listing_sources["source_a"].format == fmt


def test_other_inputs_follow_the_same_format_rules(workspace: Path) -> None:
    edit(workspace, SOURCES, "file: crm_events.csv\n  format: csv", "file: crm_events.csv\n  format: sqlite")
    assert "config/sources.yaml: events: needs exactly one of table or query" in str(load_error(workspace))
    edit(workspace, SOURCES, "format: sqlite", "format: xlsx\n  sheet: Events")
    assert load_config(workspace).sources.events.sheet == "Events"


def test_glob_is_a_wildcard_in_file_not_a_format(workspace: Path) -> None:
    edit(workspace, SOURCES, ANCHOR_A, "    format: glob\n    id: {column: ad_id}")
    message = str(load_error(workspace))
    assert "listing_sources.source_a.format: must be one of csv, tsv, json, jsonl, xlsx, sqlite" in message
    edit(workspace, SOURCES, "format: glob", "format: csv")
    edit(workspace, SOURCES, "file: source_a_dealer.csv", "file: 'listings_*.csv'")
    assert load_config(workspace).sources.listing_sources["source_a"].file == "listings_*.csv"


def test_a_new_reply_intent_is_a_config_edit(workspace: Path) -> None:
    edit(workspace, SKILL, "    available: {action: log}", "    available: {action: log}\n    test_drive: {action: handoff, patterns: ['\\btest drive\\b']}")
    intents = load_config(workspace).rules.replies.intents
    assert intents["test_drive"].action == "handoff"
    assert intents["test_drive"].patterns == ["\\btest drive\\b"]
    assert intents["stop"].combine == "union"


def test_reply_intents_must_include_stop(workspace: Path) -> None:
    path = workspace / SKILL
    text = path.read_text(encoding="utf-8")
    start = text.index("    stop:\n      action: dnc_and_handoff")
    end = text.index("    sold:\n")
    path.write_text(text[:start] + text[end:], encoding="utf-8")
    assert str(load_error(workspace)).endswith("replies.intents.stop: is required")


def test_reply_intent_names_and_actions(workspace: Path) -> None:
    edit(workspace, SKILL, "    available: {action: log}", "    available: {action: log}\n    test drive: {action: shout}")
    lines = "\n".join(load_error(workspace).lines)
    assert "replies.intents.test drive.action: must be one of dnc_and_handoff, mark_sold_and_withdraw, handoff, log" in lines
    edit(workspace, SKILL, "action: shout", "action: log")
    assert str(load_error(workspace)).endswith("replies.intents.test drive: must be a plain name (letters, digits and underscores)")


def test_regex_that_matches_every_text_warns_but_loads(workspace: Path) -> None:
    edit(workspace, SKILL, "- '\\bgift ?cards?\\b'", "- 'gift|'")
    loaded = load_config(workspace)
    assert len(loaded.warnings) == 1
    assert loaded.warnings[0].startswith("skills/drive-cars/SKILL.md: flags.deposit_request.patterns[")
    assert "regex 'gift|' matches every text" in loaded.warnings[0]


def test_reasonable_rules_that_can_match_empty_text_load(workspace: Path) -> None:
    add_check(
        workspace,
        "  - id: no_history\n    type: pattern\n    fields: [notes]\n    reason: no service history mentioned\n"
        "    patterns: ['^(?!.*\\bservice history\\b)']\n",
    )
    add_check(
        workspace,
        "  - id: blank\n    type: pattern\n    fields: [notes]\n    reason: no description\n    patterns: ['^\\s*$']\n",
    )
    warnings = load_config(workspace).warnings
    assert len(warnings) == 1  # only the lookahead rule matches every probe text
    assert "checks.no_history.patterns[0]" in warnings[0]


def test_doctor_prints_regex_warnings(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, SKILL, "- '\\bgift ?cards?\\b'", "- 'gift|'")
    code, out, _err = run_cli("doctor", "--backend", "fake")
    assert code == 0
    assert "warning: skills/drive-cars/SKILL.md: flags.deposit_request.patterns[" in out


def test_yaml_merge_keys_work_and_explicit_keys_override(workspace: Path) -> None:
    edit(workspace, DRIVECARS, "claude-opus-5-5:   {input", "claude-opus-5-5:   &opus {input")
    edit(workspace, DRIVECARS, "claude-sonnet-5-5: {input: 2.00, output: 10.00,", "claude-sonnet-5-5: {<<: *opus, input: 2.00,")
    sonnet = load_config(workspace).app.prices_usd_per_mtok["claude-sonnet-5-5"]
    assert (sonnet.input, sonnet.output, sonnet.cache_write) == (2.0, 20.0, 2.5)  # output merged, the rest explicit


def test_union_tag_that_is_also_a_key_does_not_misplace_the_error(workspace: Path) -> None:
    edit(workspace, SKILL, "status: sold\n    scope: unit", "status: sold\n    colour: red\n    scope: unit")
    assert str(load_error(workspace)).endswith("checks.sold.colour: unknown key (allowed: id, scope, report_alone, type, status)")
    edit(workspace, SKILL, "status: sold\n    colour: red\n    scope: unit", "scope: unit")
    assert str(load_error(workspace)).endswith("checks.sold.status: is required")


def test_order_key_named_key_does_not_misplace_the_error(workspace: Path) -> None:
    edit(workspace, SKILL, "{field: km}", "{field: km, key: 1}")
    assert "shortlist.default_order[2].key: unknown key" in str(load_error(workspace))


@pytest.mark.parametrize("fmt", ["${value.foo}", "${value[0]}", "${value!x}", "${value:q}", "${other}"])
def test_display_formats_never_crash(workspace: Path, run_cli: RunCli, fmt: str) -> None:
    edit(workspace, PACK, 'money: "${value:,.0f}"', f'money: "{fmt}"')
    assert str(load_error(workspace)).startswith("config/pack.yaml: display.money: invalid format")
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert "display.money" in out


def test_title_is_only_accepted_when_the_pack_defines_it(workspace: Path) -> None:
    edit(workspace, PACK, "text_fields: [title, notes]", "text_fields: [notes]")
    edit(workspace, SOURCES, "text: {title: title, notes: notes}", "text: {notes: notes}")
    edit(workspace, SOURCES, "text: {title: text, notes: text}", "text: {notes: text}")
    edit(workspace, SOURCES, "text: {title: vehicle}", "text: {}")
    lines = "\n".join(load_error(workspace).lines)
    assert "checks.variant.item: unknown item field 'title'" in lines
    assert "checks.wovr.fields: unknown item field 'title'" in lines
    assert "flags.deposit_request.fields: unknown item field 'title'" in lines


def test_numbers_in_string_lists_are_read_as_text(workspace: Path) -> None:
    edit(workspace, SOURCES, "Isuzu: [D-Max, MU-X]", "Isuzu: [D-Max, MU-X]\n  Alfa: [147, 156]")  # a make the pack lacks
    edit(workspace, SOURCES, "rego: [rego,", "rego: [rego, 42,")
    edit(workspace, SOURCES, "sold_values: [sold]", "sold_values: [sold, 2]")
    sources = load_config(workspace).sources
    assert sources.catalog["Alfa"] == ["147", "156"]
    assert sources.aliases["rego"][1] == "42"
    assert sources.listing_sources["source_d"].status.sold_values == ["sold", "2"]  # type: ignore[union-attr]


def test_a_boolean_is_not_text(workspace: Path) -> None:
    edit(workspace, SOURCES, "Isuzu: [D-Max, MU-X]", "Isuzu: [D-Max, true]")
    assert str(load_error(workspace)).endswith("catalog.Isuzu[1]: must be text")


MINIMAL_BOT = (
    "---\nname: compliance\nresponsibility: review\ndescription: Checks drafts.\nmodel: claude-haiku-5-5\n"
    "effort: null\nmax_tokens: 2000\nenabled: true\n---\nReview the draft.\n"
)


def test_a_minimal_review_bot_loads_with_the_default_settings(workspace: Path) -> None:
    (workspace / "bots" / "compliance.md").write_text(MINIMAL_BOT, encoding="utf-8")
    meta = load_config(workspace).bots["compliance"].meta
    assert meta.effort_on_retry is None
    assert meta.escalate_model is None
    assert meta.fallback_models == []
    assert meta.server_fallback is True  # the default; doctor warns when the bot's model cannot use it
    assert meta.backend is None
    assert meta.skills == []


@pytest.mark.parametrize(
    ("effort", "expected"),
    [("low", "medium"), ("medium", "high"), ("high", "xhigh"), ("xhigh", "max"), ("max", "max")],
)
def test_effort_on_retry_defaults_to_one_level_above(workspace: Path, effort: str, expected: str) -> None:
    text = MINIMAL_BOT.replace("effort: null", f"effort: {effort}")
    (workspace / "bots" / "compliance.md").write_text(text, encoding="utf-8")
    assert load_config(workspace).bots["compliance"].meta.effort_on_retry == expected


def test_an_explicit_null_effort_on_retry_stays_null(workspace: Path) -> None:
    edit(workspace, "bots/writer.md", "effort_on_retry: medium", "effort_on_retry: null")
    assert load_config(workspace).bots["writer"].meta.effort_on_retry is None
    edit(workspace, "bots/writer.md", "effort_on_retry: null\n", "")
    assert load_config(workspace).bots["writer"].meta.effort_on_retry == "medium"  # effort low, one level up


def test_required_bot_keys_are_still_required(workspace: Path) -> None:
    text = MINIMAL_BOT.replace("model: claude-haiku-5-5\n", "").replace("enabled: true\n", "")
    (workspace / "bots" / "compliance.md").write_text(text, encoding="utf-8")
    lines = load_error(workspace).lines
    assert "bots/compliance.md: model: is required" in lines
    assert "bots/compliance.md: enabled: is required" in lines


@pytest.mark.parametrize("check_id", ["wovr", "no_dealers"])
def test_pattern_check_regex_must_compile(workspace: Path, check_id: str) -> None:
    anchor = "patterns: ['\\bWOVR\\b'" if check_id == "wovr" else "patterns: ['\\bno (dealers|brokers)\\b'"
    edit(workspace, SKILL, anchor, "patterns: ['(broken'")
    assert f"checks.{check_id}.patterns[0]: invalid regex '(broken'" in str(load_error(workspace))


def test_parser_must_fit_the_field_type(workspace: Path) -> None:
    edit(workspace, SOURCES, "{column: odometer,    parse: km}", "{column: odometer,    parse: date}")
    message = str(load_error(workspace))
    assert message.endswith("listing_sources.source_a.fields.km.parse: 'date' cannot fill a number field (it fills date fields)")


def test_text_parser_cannot_fill_an_enum_field(workspace: Path) -> None:
    edit(workspace, SOURCES, "{column: seller_type, parse: enum}", "{column: seller_type, parse: text}")
    assert "source_a.fields.seller_type.parse: 'text' cannot fill an enum field" in str(load_error(workspace))


def test_parser_field_table_matches_the_pack() -> None:
    assert set(cfg.PARSER_FIELD_TYPES) == set(cfg.KNOWN_PARSERS) - {"location", "catalog_text", "regex"}


def test_regex_parse_needs_pattern_and_type(workspace: Path) -> None:
    edit(workspace, SOURCES, "{column: odometer,    parse: km}", "{column: odometer,    parse: regex, pattern: '(?P<v>\\d+)'}")
    assert "source_a.fields.km: a regex parse needs a pattern and a type" in str(load_error(workspace))
    edit(workspace, SOURCES, "pattern: '(?P<v>\\d+)'}", "pattern: '(?P<v>\\d+)', type: date}")
    assert "source_a.fields.km.type: 'date' cannot fill a number field" in str(load_error(workspace))
    edit(workspace, SOURCES, "type: date}", "type: number}")
    assert load_config(workspace).sources.listing_sources["source_a"].fields["km"].type == "number"


@pytest.mark.parametrize("argv", [["frobnicate"], ["config", "bogus"], ["--root"]])
def test_argparse_errors_exit_64(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 64
    assert "usage: drivecars" in capsys.readouterr().err


def test_no_command_exits_64(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 64
    assert "usage: drivecars" in capsys.readouterr().out


def test_help_and_version_still_exit_0() -> None:
    for flag in ("--help", "--version"):
        with pytest.raises(SystemExit) as exc:
            main([flag])
        assert exc.value.code == 0


def test_stop_must_stay_a_dnc_intent(workspace: Path) -> None:
    edit(workspace, SKILL, "stop:\n      action: dnc_and_handoff", "stop:\n      action: handoff")
    assert str(load_error(workspace)).endswith("replies.intents.stop.action: must be dnc_and_handoff (a stop is permanent)")


def test_placeholder_message_names_each_engine_variable_once(workspace: Path) -> None:
    edit(workspace, SKILL, "Thanks, {signer}", "Thanks, {signr}")
    message = str(load_error(workspace))
    assert message.count("price_ask") == 1
    assert "can use: intro, item_title, id, price_ask, signer, towbar_ask" in message


# -- stop patterns, merge keys and ask templates ----------------------------------------------------------------

STOP_PATTERNS = "patterns: ['\\bstop\\b',"
MATCHES_EVERYTHING = ["\\bstop\\b|", ".*", "(stop)?", "^"]


@pytest.mark.parametrize("pattern", MATCHES_EVERYTHING)
def test_stop_pattern_that_matches_every_text_is_an_error(workspace: Path, pattern: str) -> None:
    edit(workspace, SKILL, STOP_PATTERNS, f"patterns: ['{pattern}',")
    assert str(load_error(workspace)) == (
        f"skills/drive-cars/SKILL.md: replies.intents.stop.patterns[0]: regex '{pattern}' matches every text, "
        "so every reply would put the seller on the do-not-contact list"
    )


def test_doctor_fails_on_a_stop_pattern_that_matches_every_text(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, SKILL, STOP_PATTERNS, "patterns: ['\\bstop\\b|',")
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert out.startswith("config: FAILED")
    assert "replies.intents.stop.patterns[0]: regex '\\bstop\\b|' matches every text" in out


@pytest.mark.parametrize("pattern", MATCHES_EVERYTHING)
def test_the_same_pattern_in_a_skip_check_only_warns(workspace: Path, pattern: str) -> None:
    add_check(
        workspace,
        f"  - id: nostop\n    type: pattern\n    fields: [notes]\n    reason: no stop\n    patterns: ['{pattern}']\n",
    )
    warnings = load_config(workspace).warnings
    assert len(warnings) == 1
    assert warnings[0].startswith("skills/drive-cars/SKILL.md: checks.nostop.patterns[0]: ")
    assert f"regex '{pattern}' matches every text" in warnings[0]


def test_only_intents_that_write_dnc_are_strict(workspace: Path) -> None:
    edit(workspace, SKILL, "    available: {action: log}", "    available: {action: log, patterns: ['.*']}")
    warnings = load_config(workspace).warnings
    assert len(warnings) == 1
    assert "replies.intents.available.patterns[0]: regex '.*' matches every text" in warnings[0]
    edit(workspace, SKILL, "{action: log, patterns: ['.*']}", "{action: dnc_and_handoff, patterns: ['.*']}")
    message = str(load_error(workspace))
    assert message.startswith("skills/drive-cars/SKILL.md: replies.intents.available.patterns[0]: regex '.*' matches every text")


def test_a_specific_stop_pattern_still_loads_clean(workspace: Path) -> None:
    edit(workspace, SKILL, STOP_PATTERNS, "patterns: ['\\bstop( now)?\\b', '\\bnot interested\\b',")
    assert load_config(workspace).warnings == []


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("x:\n  <<: {a: 1, a: 2}\n  b: 3\n", "duplicate key 'a'"),
        ("x:\n  <<: &A {a: 1, a: 2}\ny: 1\n", "duplicate key 'a'"),
        ("x:\n  <<: [{a: 1}, {b: 1, b: 2}]\n", "duplicate key 'b'"),
        ("c: &C {<<: {a: 1, a: 2}}\nx:\n  <<: *C\n", "duplicate key 'a'"),
        ("c: &C {a: 1}\nd: &D {b: 2}\nx:\n  <<: *C\n  <<: *D\n", "more than one '<<' merge key in a mapping"),
        ("x:\n  <<: {a: 1}\n  b: 2\n  <<: {c: 3}\n", "more than one '<<' merge key in a mapping"),
        ("x: &x\n  <<: *x\n", "a mapping cannot be merged into itself"),
        ("x: &x\n  y:\n    <<: *x\n", "a mapping cannot be merged into itself"),
    ],
)
def test_merge_keys_are_checked_for_repeats(text: str, problem: str) -> None:
    with pytest.raises(ConfigError) as info:
        cfg._parse_yaml(text, "t.yaml")
    assert f"invalid YAML: {problem}" in str(info.value)


def test_a_repeated_key_inside_a_merged_mapping_fails_the_config(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, DRIVECARS, "claude-sonnet-5-5: {input: 2.00,", "claude-sonnet-5-5: {<<: {output: 1, output: 2}, input: 2.00,")
    assert "invalid YAML: duplicate key 'output'" in str(load_error(workspace))
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert "duplicate key 'output'" in out


@pytest.mark.parametrize(
    ("text", "key", "expected"),
    [
        ("c: &C {a: 1, b: 1}\nb: &B\n  <<: *C\n  b: 2\nx:\n  <<: *B\n  c: 3\n", "x", {"a": 1, "b": 2, "c": 3}),
        ("c: &C {a: 1}\nd: &D {a: 2, b: 2}\nx:\n  <<: [*C, *D]\n", "x", {"a": 1, "b": 2}),
        ("c: &C {a: 1}\nx:\n  <<: *C\ny:\n  <<: *C\n  a: 5\n", "y", {"a": 5}),
        ("c: &C {p: 1}\na:\n  <<: [&B {<<: *C, p: 2}]\nd: *B\n", "d", {"p": 2}),
    ],
)
def test_legitimate_merges_still_load(text: str, key: str, expected: dict[str, int]) -> None:
    assert cfg._parse_yaml(text, "t.yaml")[key] == expected


def test_ask_templates_may_use_the_item_and_nothing_else(workspace: Path) -> None:
    edit(workspace, SKILL, ' Does it have a towbar fitted?"', ' Does your {item_title} (listing {id}) have a towbar fitted?"')
    assert load_config(workspace).warnings == []
    edit(workspace, SKILL, "have a towbar fitted?", "have a towbar fitted, {signer}?")
    message = str(load_error(workspace))
    assert message.endswith("templates.towbar_ask: unknown placeholder '{signer}'; this template can use: item_title, id, and the item fields")


# -- a tolerance on min/max checks -------------------------------------------------------------------------------

BUDGET_LIMIT = "    limit: budget\n"


@pytest.mark.parametrize(("written", "stored"), [("500", 500.0), ("0", 0.0), ("2.5", 2.5), ('"5%"', "5%"), ("5%", "5%"), ("12.5%", "12.5%")])
def test_a_max_check_takes_a_number_or_a_percentage_tolerance(workspace: Path, written: str, stored: Any) -> None:
    edit(workspace, SKILL, BUDGET_LIMIT, f"{BUDGET_LIMIT}    tolerance: {written}\n")
    loaded = load_config(workspace)
    checks = {c.id: c for c in loaded.rules.checks}
    assert checks["budget"].tolerance == stored  # type: ignore[union-attr]
    assert checks["km"].tolerance is None  # type: ignore[union-attr]
    assert loaded.warnings == []


@pytest.mark.parametrize("written", ["-1", "abc", "true", "150%", "-5%", "[5]", "'5 percent'", ".nan"])
def test_a_bad_tolerance_is_refused(workspace: Path, written: str) -> None:
    edit(workspace, SKILL, BUDGET_LIMIT, f"{BUDGET_LIMIT}    tolerance: {written}\n")
    assert str(load_error(workspace)) == (
        "skills/drive-cars/SKILL.md: checks.budget.tolerance: must be a number of at least 0, "
        "or a percentage from 0% to 100% such as '5%'"
    )


def test_tolerance_belongs_to_min_and_max_checks_only(workspace: Path) -> None:
    edit(workspace, SKILL, "    max: year_max\n", "    max: year_max\n    tolerance: 1\n")
    assert str(load_error(workspace)).startswith("skills/drive-cars/SKILL.md: checks.year.tolerance: unknown key")


def test_tolerance_helper_turns_a_percentage_into_an_amount() -> None:
    assert cfg.tolerance_amount(None, 38000) == 0.0
    assert cfg.tolerance_amount(500.0, 38000) == 500.0
    assert cfg.tolerance_amount("5%", 38000) == 1900.0
    assert cfg.is_percent("5%") and not cfg.is_percent(5.0) and not cfg.is_percent(None)


DATE_CHECK = (
    "  - id: listed_from\n    type: min\n    item: listed\n    limit: listed_from\n    tolerance: {tolerance}\n"
    "  - id: make_model\n"
)


def test_a_percentage_tolerance_on_a_date_field_is_refused(workspace: Path) -> None:
    edit(workspace, PACK, "  budget:", "  listed_from:      {type: date,   label: listed from}\n  budget:")
    edit(workspace, SKILL, "  - id: make_model\n", DATE_CHECK.format(tolerance="10%"))
    assert str(load_error(workspace)) == (
        "skills/drive-cars/SKILL.md: checks.listed_from.tolerance: '10%' is a percentage, but 'listed' is a date "
        "field; give a number of days"
    )


def test_a_number_tolerance_on_a_date_field_is_days(workspace: Path) -> None:
    edit(workspace, PACK, "  budget:", "  listed_from:      {type: date,   label: listed from}\n  budget:")
    edit(workspace, SKILL, "  - id: make_model\n", DATE_CHECK.format(tolerance="3"))
    assert load_config(workspace).rules.checks[0].tolerance == 3.0  # type: ignore[union-attr]


# -- routing.no_owner names a staff role of the vocabulary -----------------------------------------------------------


def test_no_owner_must_name_a_role_of_the_vocabulary(workspace: Path) -> None:
    edit(workspace, SKILL, "no_owner: admin", "no_owner: manager")
    assert str(load_error(workspace)) == (
        "skills/drive-cars/SKILL.md: routing.no_owner: unknown role 'manager'; use admin, "
        "or add the role to vocabulary in config/pack.yaml"
    )


def test_no_owner_can_name_a_role_the_pack_adds(workspace: Path) -> None:
    edit(workspace, PACK, "  admin: admin\n", "  admin: admin\n  manager: sales manager\n")
    edit(workspace, SKILL, "no_owner: admin", "no_owner: manager")
    loaded = load_config(workspace)
    assert loaded.rules.routing.no_owner == "manager"
    assert loaded.pack.vocabulary.extra_roles == {"manager": "sales manager"}
    assert loaded.pack.vocabulary.word("manager") == "sales manager"
    assert loaded.pack.vocabulary.word("admin") == "admin"
    assert loaded.warnings == []


@pytest.mark.parametrize("role", ["owner", "request", "item", "unit", "counterparty"])
def test_no_owner_cannot_name_a_role_that_is_not_staff(workspace: Path, role: str) -> None:
    edit(workspace, SKILL, "no_owner: admin", f"no_owner: {role}")
    assert str(load_error(workspace)) == (
        f"skills/drive-cars/SKILL.md: routing.no_owner: '{role}' is not a role that can take the work of a request "
        "with no owner; use admin, or add the role to vocabulary in config/pack.yaml"
    )


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("  sales manager: x\n", "config/pack.yaml: vocabulary: role 'sales manager' must be a plain name (letters, digits and underscores)"),
        ("  manager: ''\n", "config/pack.yaml: vocabulary.manager: must not be empty"),
        ("  manager: [a, b]\n", "config/pack.yaml: vocabulary.manager: must be text"),
    ],
)
def test_an_added_role_needs_a_plain_name_and_a_word(workspace: Path, line: str, problem: str) -> None:
    edit(workspace, PACK, "  admin: admin\n", f"  admin: admin\n{line}")
    assert str(load_error(workspace)) == problem


def test_the_six_vocabulary_roles_are_still_required(workspace: Path) -> None:
    edit(workspace, PACK, "  admin: admin\n", "  admn: admin\n")
    assert "config/pack.yaml: vocabulary.admin: is required" in load_error(workspace).lines


# -- composite mappings must fill fields the pack has ------------------------------------------------------------------


def test_the_vehicle_mapping_needs_every_field_it_fills(workspace: Path) -> None:
    edit(workspace, PACK, "  variant:      {type: text,   label: variant}\n", "")
    lines = load_error(workspace).lines
    problem = "the vehicle mapping fills year, make, model, variant; add variant to item_fields in config/pack.yaml"
    for key in ("listing_sources.source_a.fields.vehicle", "listing_sources.source_b.fields.vehicle",
                "listing_sources.source_d.fields.vehicle", "changes.new_listing_patterns.vehicle"):  # fmt: skip
        assert f"config/sources.yaml: {key}: {problem}" in lines, key


def test_the_location_mapping_needs_city_and_state(workspace: Path) -> None:
    edit(workspace, PACK, "  state:        {type: text,   label: state}\n", "")
    lines = load_error(workspace).lines
    problem = "the location mapping fills city, state; add state to item_fields in config/pack.yaml"
    assert f"config/sources.yaml: listing_sources.source_a.fields.location: {problem}" in lines
    assert f"config/sources.yaml: listing_sources.source_b.fields.location: {problem}" in lines


def test_a_composite_field_must_have_a_type_it_can_hold(workspace: Path) -> None:
    edit(workspace, PACK, "  year:         {type: int,    label: year}", "  year:         {type: date,   label: year}")
    lines = load_error(workspace).lines
    assert (
        "config/sources.yaml: listing_sources.source_a.fields.vehicle: the vehicle mapping fills year as int or "
        "number, but config/pack.yaml makes it a date field"
    ) in lines


def test_a_pack_without_composites_needs_none_of_their_fields(workspace: Path) -> None:
    assert set(cfg.COMPOSITE_FIELDS) == set(cfg.COMPOSITE_PARSERS)
    assert list(cfg.COMPOSITE_FIELDS["vehicle"]) == ["year", "make", "model", "variant"]
    assert list(cfg.COMPOSITE_FIELDS["location"]) == ["city", "state"]


def test_doctor_exits_3_when_a_composite_field_is_missing(workspace: Path, run_cli: RunCli) -> None:
    edit(workspace, PACK, "  state:        {type: text,   label: state}\n", "")
    code, out, _err = run_cli("doctor")
    assert code == 3
    assert "config: FAILED" in out
    assert "the location mapping fills city, state" in out


# -- the pack timezone, a fixed UTC offset ------------------------------------------------------------------------------

TZ_LINE = 'timezone: "+10:00"'


def test_the_shipped_pack_names_its_timezone(workspace: Path) -> None:
    from datetime import timedelta

    pack = load_config(workspace).pack
    assert pack.timezone == "+10:00"
    assert pack.tzinfo.utcoffset(None) == timedelta(hours=10)


@pytest.mark.parametrize(
    ("written", "minutes"),
    [('"+05:30"', 330), ('"-03:30"', -210), ('"+00:00"', 0), ('"-00:00"', 0), ('"+14:00"', 840), ('"-12:00"', -720), ("'+09:45'", 585)],
)
def test_a_fixed_utc_offset_loads(workspace: Path, written: str, minutes: int) -> None:
    from datetime import timedelta

    edit(workspace, PACK, TZ_LINE, f"timezone: {written}")
    assert load_config(workspace).pack.tzinfo.utcoffset(None) == timedelta(minutes=minutes)


@pytest.mark.parametrize(
    "written",
    ['"+5:00"', '"+10"', '"UTC"', '"Australia/Brisbane"', '"+15:00"', '"-13:00"', '"+10:60"', '"10:00"', '""', '"+10:00 "', '"Z"'],
)
def test_anything_but_a_fixed_offset_is_refused(workspace: Path, written: str) -> None:
    edit(workspace, PACK, TZ_LINE, f"timezone: {written}")
    assert str(load_error(workspace)) == (
        "config/pack.yaml: timezone: must be a fixed UTC offset from -12:00 to +14:00 written +HH:MM, "
        "such as +10:00 (no daylight-saving rules)"
    )


def test_an_unquoted_offset_gets_a_hint(workspace: Path) -> None:
    edit(workspace, PACK, TZ_LINE, "timezone: +10:00")  # YAML 1.1 reads this as the number 600
    assert str(load_error(workspace)) == (
        'config/pack.yaml: timezone: write the offset in quotes, such as "+10:00" '
        "(YAML reads an unquoted +10:00 as a number)"
    )


def test_the_timezone_is_required(workspace: Path) -> None:
    edit(workspace, PACK, TZ_LINE, "")
    assert "config/pack.yaml: timezone: is required" in load_error(workspace).lines


def test_read_settings_take_the_pack_timezone_for_zone_less_times(workspace: Path) -> None:
    from datetime import timedelta

    from drivecars.inputs import read_events
    from drivecars.models import ReadSettings

    assert ReadSettings.from_loaded(load_config(workspace)).timezone.utcoffset(None) == timedelta(hours=10)
    edit(workspace, PACK, TZ_LINE, 'timezone: "+05:30"')
    loaded = load_config(workspace)
    settings = ReadSettings.from_loaded(loaded)
    assert settings.timezone.utcoffset(None) == timedelta(hours=5, minutes=30)
    path = workspace / "events.csv"
    path.write_text(
        "event_id,time,pipeline,deal_id,from_stage,to_stage,customer,salesman,make,model,variant_keywords,"
        "year_min,year_max,max_km,budget,notes\n"
        "EV-01,2026-12-21T08:02,B2C,DC-601,New,Sourcing,A.,Jack,Toyota,RAV4,,,,,38000,\n"
        "EV-02,2026-12-21T08:02+10:00,B2C,DC-602,New,Sourcing,B.,Jack,Toyota,RAV4,,,,,38000,\n",
        encoding="utf-8",
    )
    events, errors = read_events(path, loaded.sources.events, settings)
    assert errors == []
    offsets = {e.event_id: e.time.utcoffset() for e in events}
    assert offsets == {"EV-01": timedelta(hours=5, minutes=30), "EV-02": timedelta(hours=10)}


def test_the_pack_schema_lists_the_timezone_and_extra_roles() -> None:
    schema = cfg.Pack.model_json_schema()
    assert "timezone" in schema["required"]
    assert schema["properties"]["timezone"]["pattern"] == cfg.UTC_OFFSET_PATTERN
    vocabulary = schema["$defs"]["Vocabulary"]
    assert vocabulary["additionalProperties"]["type"] == "string"


# -- settings that would break a guarantee, change nothing, or blur whose rule a reason names ---------------------


def test_merge_contact_all_is_refused_because_it_breaks_never_contact_twice(workspace: Path) -> None:
    edit(workspace, SKILL, "contact: cheapest", "contact: all")
    lines = "\n".join(load_error(workspace).lines)
    assert (
        "merge.contact: 'all' would send more than one enquiry about the same unit, which breaks "
        "never-contact-twice (one enquiry per unit, ever); use cheapest"
    ) in lines


def test_count_pending_false_is_refused_because_it_breaks_never_contact_twice(workspace: Path) -> None:
    edit(workspace, SKILL, "count_pending: true", "count_pending: false")
    lines = "\n".join(load_error(workspace).lines)
    assert (
        "contacts.count_pending: false would let a second enquiry go to someone who already has one pending, "
        "which breaks never-contact-twice; set it to true"
    ) in lines


def test_contacted_when_drafted_is_refused_because_a_contact_row_means_a_message_was_approved(workspace: Path) -> None:
    edit(workspace, SKILL, "contacted_when: approved", "contacted_when: drafted")
    lines = "\n".join(load_error(workspace).lines)
    assert "contacts.contacted_when: 'drafted' is not allowed: a contact row is written only when a message is approved" in lines
    assert "use approved" in lines


@pytest.mark.parametrize("command", [("doctor",), ("run", "--date", "2026-12-21", "--inbox", "data/day1", "--backend", "fake")])
def test_a_config_with_contacted_when_drafted_exits_3_for_every_command_that_loads_it(
    workspace: Path, run_cli: RunCli, command: tuple[str, ...]
) -> None:
    edit(workspace, SKILL, "contacted_when: approved", "contacted_when: drafted")
    code, out, _err = run_cli(*command)
    assert code == 3
    assert "a contact row is written only when a message is approved" in out
    assert not (workspace / "state" / "drivecars.db").exists()  # nothing was run


def test_contacted_when_approved_is_the_one_value_both_packs_ship(workspace: Path) -> None:
    for text in (
        (workspace / SKILL).read_text(encoding="utf-8"),
        (Path(__file__).resolve().parents[2] / "packs" / "rehearsal" / "skills" / "rental-search" / "SKILL.md").read_text(encoding="utf-8"),
    ):
        assert "contacted_when: approved" in text
    assert cfg.load_config(workspace).rules.contacts.contacted_when == "approved"


def test_unit_level_and_the_checks_scope_must_agree_both_ways(workspace: Path) -> None:
    edit(workspace, SKILL, "unit_level: [sold, wovr]", "unit_level: [sold]")
    lines = "\n".join(load_error(workspace).lines)
    assert "merge.unit_level: check 'wovr' has scope: unit, so list it here (or give it scope: item)" in lines


@pytest.mark.parametrize("new_id", list(cfg.ENGINE_IDS))
def test_a_check_id_may_not_be_an_engine_name(workspace: Path, new_id: str) -> None:
    edit(workspace, SKILL, "  - id: no_dealers\n", f"  - id: {new_id}\n")
    lines = "\n".join(load_error(workspace).lines)
    assert f"checks.{new_id}: '{new_id}' is a name the engine gives its own reasons and markers" in lines


def test_a_flag_id_may_not_be_an_engine_name(workspace: Path) -> None:
    edit(workspace, SKILL, "  - id: deposit_request\n", "  - id: dnc\n")
    lines = "\n".join(load_error(workspace).lines)
    assert "flags.dnc: 'dnc' is a name the engine gives its own reasons and markers" in lines


def test_a_check_and_a_flag_may_not_share_an_id(workspace: Path) -> None:
    edit(workspace, SKILL, "  - id: no_dealers\n", "  - id: deposit_request\n")
    lines = "\n".join(load_error(workspace).lines)
    assert "checks.deposit_request: 'deposit_request' is also a flag id; a check and a flag need different ids" in lines


def test_the_engine_names_come_from_one_table() -> None:
    from drivecars import rules

    used = {rules.RULE_TRIGGER, rules.RULE_EVENTS, rules.RULE_CRITERIA, rules.RULE_ROUTING, rules.RULE_DNC,
            rules.RULE_CONTACTS, rules.PRICE_NOT_LISTED, rules.REGO_CONFLICT}  # fmt: skip
    assert used == set(cfg.ENGINE_IDS)


def test_must_agree_names_item_fields(workspace: Path) -> None:
    edit(workspace, SKILL, "must_agree: [make, model]", "must_agree: [make, colour]")
    assert "merge.must_agree[1]: unknown item field 'colour'" in "\n".join(load_error(workspace).lines)
    edit(workspace, SKILL, "must_agree: [make, colour]", "must_agree: []")
    assert "merge.must_agree: must not be empty" in "\n".join(load_error(workspace).lines)


def test_trigger_to_stage_takes_one_stage_or_a_list(workspace: Path) -> None:
    assert load_config(workspace).rules.trigger.to_stage == ["Sourcing"]
    edit(workspace, SKILL, "  to_stage: Sourcing ", "  to_stage: [Sourcing, Re-Sourcing] ")
    assert load_config(workspace).rules.trigger.to_stage == ["Sourcing", "Re-Sourcing"]
    edit(workspace, SKILL, "  to_stage: [Sourcing, Re-Sourcing] ", "  to_stage: [] ")
    assert "trigger.to_stage: must not be empty" in "\n".join(load_error(workspace).lines)


def test_in_set_excluded_values_are_checked_like_allowed_ones(workspace: Path) -> None:
    edit(workspace, SKILL, "    item: seller_type\n    allowed: []",
         "    item: seller_type\n    allowed: [dealer]\n    excluded: [dealer, bogus]")  # fmt: skip
    lines = "\n".join(load_error(workspace).lines)
    assert "checks.seller_type.excluded[0]: 'dealer' is both allowed and excluded" in lines
    assert "checks.seller_type.excluded[1]: 'bogus' is not one of dealer, private, wholesale, unknown" in lines


def test_in_set_values_are_converted_for_excluded_too(workspace: Path) -> None:
    edit(workspace, SKILL, "    item: state\n    allowed: []", "    item: state\n    allowed: []\n    excluded: [NSW]")
    edit(workspace, SKILL, "    item: seller_type\n    allowed: []", "    item: seller_type\n    allowed: []\n    if_missing: pass")
    checks = {c.id: c for c in load_config(workspace).rules.checks}
    assert checks["state"].excluded == ["NSW"]  # type: ignore[union-attr]
    assert checks["seller_type"].if_missing == "pass"  # type: ignore[union-attr]
    edit(workspace, SKILL, "    if_missing: pass", "    if_missing: price_not_listed")
    assert "checks.seller_type.if_missing: must be one of fail, pass" in "\n".join(load_error(workspace).lines)


def test_risk_marks_a_pattern_check_only(workspace: Path) -> None:
    checks = {c.id: c for c in load_config(workspace).rules.checks}
    assert checks["wovr"].risk is True and checks["no_dealers"].risk is False  # type: ignore[union-attr]
    edit(workspace, SKILL, "    status: sold\n", "    status: sold\n    risk: true\n")
    assert "checks.sold.risk: unknown key" in "\n".join(load_error(workspace).lines)


# -- the words the core prints come from the pack, and a missing or bad one is a config error ----------------------


def drop_line(root: Path, rel: str, key: str) -> None:
    """Remove the one line of a workspace file that starts with ``key`` (indentation ignored)."""
    path = root / rel
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [line for line in lines if not line.lstrip().startswith(key)]
    assert len(kept) == len(lines) - 1, f"{key!r} is not exactly one line of {rel}"
    path.write_text("".join(kept), encoding="utf-8")


@pytest.mark.parametrize("key", ["request_plural", "unit_plural", "counterparty_plural", "sold", "condition_topics"])
def test_a_word_the_core_prints_is_required_and_names_the_key(workspace: Path, key: str) -> None:
    drop_line(workspace, PACK, f"{key}:")
    assert f"config/pack.yaml: vocabulary.{key}: is required" in load_error(workspace).lines


def test_the_shipped_packs_carry_their_own_words(workspace: Path) -> None:
    words = load_config(workspace).pack.vocabulary
    assert (words.request_plural, words.unit_plural, words.counterparty_plural) == ("deals", "cars", "sellers")
    assert (words.sold, words.condition_topics) == ("sold", "condition and service history")
    rehearsal = load_config(REPO_ROOT / "packs" / "rehearsal").pack.vocabulary
    assert (rehearsal.request_plural, rehearsal.unit_plural, rehearsal.counterparty_plural) == (
        "requests", "properties", "agents",
    )  # fmt: skip
    assert (rehearsal.sold, rehearsal.condition_topics) == ("leased", "condition and lease terms")


@pytest.mark.parametrize("key", ["note_line", "note_listed", "note_flagged", "counterparty_line"])
def test_a_line_template_is_required(workspace: Path, key: str) -> None:
    drop_line(workspace, PACK, f"{key}:")
    assert f"{key} is required" in str(load_error(workspace))


@pytest.mark.parametrize("key", ["note_line", "note_listed", "note_flagged"])
def test_a_note_line_with_an_unknown_placeholder_names_the_file_and_key(workspace: Path, key: str) -> None:
    path = workspace / PACK
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    index = next(i for i, line in enumerate(lines) if line.lstrip().startswith(f"{key}:"))
    lines[index] = f'  {key}: "{{year}} {{colour}}"\n'
    path.write_text("".join(lines), encoding="utf-8")
    message = str(load_error(workspace))
    assert message.startswith(f"config/pack.yaml: display.{key}: unknown placeholder '{{colour}}'; use ")


def test_a_note_line_with_a_stray_brace_is_a_config_error(workspace: Path) -> None:
    edit(workspace, PACK, '"{id}, {seller_type}, {city}, {state}"', '"{id}, {seller_type"')
    assert "display.note_listed: a brace is not part of a {name}" in str(load_error(workspace))


def test_the_counterparty_line_takes_text_and_enum_fields_only(workspace: Path) -> None:
    edit(workspace, PACK, '"{city} {seller_type|seller}"', '"{city} {km}"')
    message = str(load_error(workspace))
    assert "display.counterparty_line: unknown placeholder '{km}'" in message
    assert "(text and enum item fields only)" in message


def test_an_enum_word_must_belong_to_one_of_its_values(workspace: Path) -> None:
    edit(workspace, PACK, "wholesale: wholesaler}", "auction: auctioneer}")
    message = str(load_error(workspace))
    assert message == (
        "config/pack.yaml: item_fields.seller_type: words names 'auction', which is not one of the values "
        "(dealer, private, wholesale, unknown)"
    )


def test_words_belong_to_an_enum_field_only(workspace: Path) -> None:
    edit(workspace, PACK, "  city:         {type: text,   label: city}", "  city:         {type: text,   label: city, words: {x: y}}")
    assert "words only apply to an enum field" in str(load_error(workspace))


# -- labels: what a person or a bot reads for an engine id -------------------------------------------------------------


def add_labels(root: Path, *lines: str) -> None:
    path = root / PACK
    path.write_text(path.read_text(encoding="utf-8").rstrip("\n") + "\nlabels:\n" + "".join(f"  {line}\n" for line in lines), encoding="utf-8")


def test_a_pack_may_label_an_engine_id_and_the_first_pack_needs_none(workspace: Path) -> None:
    assert load_config(workspace).pack.labels == {}
    add_labels(workspace, "seller_enquiry: lead_enquiry", "deals_searched: requests_searched", "rego_conflict: key_conflict")
    assert load_config(workspace).pack.labels == {
        "seller_enquiry": "lead_enquiry", "deals_searched": "requests_searched", "rego_conflict": "key_conflict",
    }  # fmt: skip


def test_a_label_for_a_name_the_engine_does_not_know_is_a_config_error(workspace: Path) -> None:
    add_labels(workspace, "no_such_id: x")
    message = str(load_error(workspace))
    assert message.startswith("config/pack.yaml: labels.no_such_id: 'no_such_id' is not an engine id; the ids are: internal_note, ")
    assert "mark_sold_and_withdraw" in message and "deals_searched" in message and "rego_conflict" in message


@pytest.mark.parametrize("text", ["two words", "bad[tag]", "a" * 41, "1st", "has,comma", "line\nbreak", "{x}"])
def test_a_label_that_is_not_one_plain_word_is_a_config_error(workspace: Path, text: str) -> None:
    add_labels(workspace, f'seller_enquiry: "{text}"')
    assert "labels.seller_enquiry: must be one plain word of letters, digits, '_' and '-'" in str(load_error(workspace))


def test_a_label_may_not_be_another_ids_name_or_another_labels_word(workspace: Path) -> None:
    add_labels(workspace, "seller_enquiry: handoff")
    assert "labels.seller_enquiry: 'handoff' is the engine's own id for something else" in str(load_error(workspace))
    (workspace / PACK).write_text((workspace / PACK).read_text(encoding="utf-8").split("labels:")[0], encoding="utf-8")
    add_labels(workspace, "seller_enquiry: lead", "deals_held: lead")
    assert "labels.deals_held: 'lead' is already the label of seller_enquiry" in str(load_error(workspace))


def test_a_bad_label_stops_the_cli_with_exit_3(workspace: Path, run_cli: RunCli) -> None:
    add_labels(workspace, "no_such_id: x")
    code, out, _err = run_cli("doctor")
    assert code == 3 and "config/pack.yaml: labels.no_such_id" in out


def test_every_engine_id_the_core_shows_can_be_labelled() -> None:
    from drivecars.config import ATTENTION_FLAGS, COUNT_NAMES, ENGINE_IDS, INTENT_ACTIONS, QUEUE_KINDS, label_ids
    from drivecars.pipeline import COUNT_KEYS
    from drivecars.queue import KINDS

    ids = set(label_ids())
    assert set(QUEUE_KINDS) | set(INTENT_ACTIONS) | set(COUNT_NAMES) | set(ENGINE_IDS) | set(ATTENTION_FLAGS) <= ids
    assert {"deal_closed", "unsolicited", "first_contact", "review_flag", "stale_draft"} <= ids  # the attention flags
    assert KINDS == QUEUE_KINDS and COUNT_KEYS == COUNT_NAMES  # one definition, in config.py
    assert {"seller_enquiry", "deals_searched", "queued_seller_enquiry", "mark_sold_and_withdraw", "rego_conflict"} <= ids


def test_the_item_status_sold_is_given_by_the_vocabulary_and_not_by_a_label(workspace: Path) -> None:
    from drivecars.config import engine_id_tables, label_ids

    assert "sold" not in label_ids() and "sold" in engine_id_tables()["item statuses"]
    add_labels(workspace, "sold: leased")
    assert any(
        line == "config/pack.yaml: labels.sold: the word for an item that is no longer available is vocabulary.sold, not a label"
        for line in load_error(workspace).lines
    ), load_error(workspace).lines


def test_a_line_template_is_rendered_with_sample_values_at_load(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A template a run would print with a placeholder left in it is a config error, not a surprise in a note
    (the old render cut the line at every ", ", also inside a placeholder's own text)."""
    edit(workspace, PACK, '"{id}, {seller_type}, {city}, {state}"', '"{id}, {seller_type|private, unknown}, {city}"')
    load_config(workspace)  # a comma inside a placeholder's own text is fine

    def naive(template: str, value_of: Any) -> str:
        get = value_of.get if hasattr(value_of, "get") else value_of
        return ", ".join(re.sub(r"\{(\w+)(?:\|([^{}|]*))?\}", lambda m: get(m.group(1)) or m.group(2) or "", p)
                         if "|" not in p else p for p in template.split(", "))  # fmt: skip

    monkeypatch.setattr(cfg, "render_line", naive)
    lines = load_error(workspace).lines
    assert any(
        line.startswith("config/pack.yaml: display.note_listed: is shown as '") and line.endswith("a placeholder is left in the line")
        for line in lines
    ), lines


def test_a_label_may_not_be_the_name_of_a_check_a_flag_or_a_reply_intent(workspace: Path) -> None:
    add_labels(workspace, "rego_conflict: no_dealers")  # no_dealers is a check of the pack
    lines = load_error(workspace).lines
    assert (
        "config/pack.yaml: labels.rego_conflict: 'no_dealers' is also the name of a check, a flag or a reply intent in the rules; use another word"
        in lines
    )
    (workspace / PACK).write_text((workspace / PACK).read_text(encoding="utf-8").split("labels:")[0], encoding="utf-8")
    add_labels(workspace, "seller_enquiry: negotiate")  # a reply intent of the pack
    assert any("labels.seller_enquiry: 'negotiate' is also the name of" in line for line in load_error(workspace).lines)
