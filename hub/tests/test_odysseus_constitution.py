"""Pins Odysseus's constitution. Protected: Odysseus's self-built changes may not edit this file."""

import math

from hub.agents.odysseus import constitution as c


def test_budget_is_zero_and_serpapi_forbidden():
    assert c.BUDGET_EUR == 0
    assert "serpapi" in c.FORBIDDEN_TOOLS
    assert "EUR 0" in c.HARD_RULES and "Never contact" in c.HARD_RULES
    assert "legal and honest" in c.HARD_RULES
    assert "data processing agreement" in c.HARD_RULES  # client products may handle their customers' data lawfully


def test_score_weights_are_fixed_and_sum_to_one():
    assert math.isclose(sum(c.SCORE_WEIGHTS.values()), 1.0)
    assert c.SCORE_WEIGHTS["money"] == 0.75  # owner: making money is the sole purpose
    assert math.isclose(sum(c.MONEY["with_revenue"].values()), 1.0)
    assert math.isclose(sum(c.MONEY["before_revenue"].values()), 1.0)
    assert c.MONEY["milestones"]["paying_customer"] == 1.0
    assert set(c.SCORE_PENALTIES) == {"dead_link_rate", "contradiction_rate", "cost"}


def test_builder_can_never_touch_its_own_rules():
    for path in ("hub/src/hub/agents/odysseus/constitution.py", "hub/src/hub/agents/odysseus/builder.py",
                 "hub/tests/test_odysseus_constitution.py"):
        assert path in c.BUILD_PROTECTED
    assert all(p.startswith(("hub/src/hub/agents/odysseus/", "hub/tests/")) for p in c.BUILD_ALLOWED)
    assert {"hub/.env", "hub/data/*", "CLAUDE.md"} <= set(c.BUILD_PROTECTED)
    assert c.MAX_BUILDS_PER_NIGHT == 1


def test_strategy_knobs_never_include_rules_or_score():
    forbidden = {"hard_rules", "mission", "purpose", "score_weights", "money", "budget", "gates", "build_allowed"}
    assert forbidden.isdisjoint(c.STRATEGY_KNOBS)


def test_opportunity_limits_and_outreach_rules():
    assert c.MAX_OPPORTUNITIES_PER_DAY == 3
    assert c.NO_REPITCH_DAYS >= 180
    assert "opt-out" in c.OUTREACH_RULES and "prior consent" in c.OUTREACH_RULES
    assert "never a private" in c.OUTREACH_RULES


def test_big_pain_and_success_ranking_rules():
    assert c.IDEA_RANKING == "success_chance_then_value_per_hour"
    assert c.PAIN_MIN_HOURS_SAVED_PER_WEEK >= 5 and c.PAIN_MIN_VALUE_EUR_PER_MONTH >= 600
    assert c.LABOUR_COST_EUR_PER_HOUR["NL"] > c.LABOUR_COST_EUR_PER_HOUR["PL"] > 0
    assert "end to end" in c.PRODUCT_RULES and "No copy-paste tools" in c.PRODUCT_RULES
    assert c.CALIBRATION_MIN_SENT >= 5


def test_research_modes():
    assert c.RESEARCH_MODES["deep"]["critic"] and c.RESEARCH_MODES["deep"]["company_deep_dive"]
    assert c.RESEARCH_MODES["deep"]["max_sources"] > c.RESEARCH_MODES["normal"]["max_sources"]
    assert c.DEEP_SCHEDULE == "night_only"


def test_self_build_flow_and_dependency_lock():
    assert c.BUILD_FLOW == "nightly_auto_build_owner_approves_merge"
    assert {"hub/pyproject.toml", "hub/uv.lock", "app/package.json"} <= set(c.BUILD_PROTECTED)
    assert 0 < c.BUILD_MAX_DIFF_LINES <= 3000


def test_website_idea_rules():
    assert c.WEBSITE_IDEA["kind"] == "website" and c.WEBSITE_IDEA["publish"] == "owner_only"
    assert c.WEBSITE_IDEA["min_reviews"] >= 20 and c.WEBSITE_IDEA["demo_first"]
    assert "never publish" in c.WEBSITE_RULES and "never invent" in c.WEBSITE_RULES


def test_owner_profile_and_markets_come_from_agent_settings():
    from hub.agents.odysseus.scout import _outreach_rules
    from hub.agents.odysseus.store import OdysseusIdea, load_playbook
    from hub.agents.odysseus.strategy import prompt_prefix
    from hub.core.db import AgentSetting, session

    description = "a developer who builds scheduling tools"
    with session() as db:
        db.add(AgentSetting(agent="odysseus", data={"owner_profile": description, "markets": ["Germany"]}))
        db.commit()
        load_playbook(db)
        assert db.get(OdysseusIdea, 1).markets == ["Germany"]
        assert db.get(OdysseusIdea, 2).markets == ["Germany"]
        prompt = prompt_prefix(db, {})
    assert description in prompt and '"markets": ["Germany"]' in prompt
    assert description in _outreach_rules()
    assert description not in c.MISSION
