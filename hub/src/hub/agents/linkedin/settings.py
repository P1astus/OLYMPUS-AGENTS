"""Owner settings for the LinkedIn plug-in."""

from pydantic import BaseModel, Field

from hub.core.db import AgentSetting, session, utcnow


class LinkedInSettings(BaseModel):
    persona: str = Field(
        default=(
            "Fill in your LinkedIn niche, intended audience, goals, and voice. "
            "Include a few examples of your own posts."
        ),
        description="Your niche, audience, goals, and examples of how you write.",
    )
    topics: list[str] = Field(
        default_factory=list, description="Topics to follow and write about."
    )
    banned_topics: list[str] = Field(
        default_factory=list, description="Topics to avoid in posts."
    )
    posts_per_week: int = Field(
        default=2, ge=0, description="Weekly target for scheduled post drafts. Zero disables scheduled drafts."
    )


def load_settings() -> LinkedInSettings:
    with session() as db:
        row = db.get(AgentSetting, "linkedin")
        return LinkedInSettings.model_validate(row.data) if row else LinkedInSettings()


def save_settings(data: LinkedInSettings | dict) -> LinkedInSettings:
    data = LinkedInSettings.model_validate(data)
    with session() as db:
        row = db.get(AgentSetting, "linkedin") or AgentSetting(agent="linkedin")
        row.data = data.model_dump(mode="json")
        row.updated_at = utcnow()
        db.add(row)
        db.commit()
    return data
