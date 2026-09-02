"""Inject skill content into the system prompt with per-session deduplication."""

from __future__ import annotations

from .loader import Skill

_SKILL_HEADER = """
<!-- Shepherd skills — injected automatically from the skills/ directory -->
<!-- Each skill below was matched by trigger words in the user's message. -->
""".strip()


def inject_skills(
    skills: list[Skill],
    system_prompt: str | None = None,
    *,
    injected_names: set[str] | None = None,
) -> tuple[str | None, set[str]]:
    """Append skill content to *system_prompt*, skipping already-injected skills.

    Args:
        skills: The matched skills to inject (typically from
            :meth:`SkillLoader.find_by_trigger`).
        system_prompt: An optional base system prompt.  If *None*, the
            returned prompt contains only the skill content.
        injected_names: A set of skill names that have already been
            injected in this session.  Skills whose name is in this set
            are skipped.  The set is mutated in-place to include the
            names of the newly injected skills.

    Returns:
        A ``(prompt, names)`` tuple where *prompt* is the augmented system
        prompt (or *None* if nothing new was injected) and *names* is the
        updated set of injected skill names.
    """
    if injected_names is None:
        injected_names = set()

    fresh = [s for s in skills if s.name not in injected_names]
    if not fresh:
        return system_prompt, injected_names

    for s in fresh:
        injected_names.add(s.name)

    skill_blocks: list[str] = []
    for s in fresh:
        block = f"## Skill: {s.name}\n\n{s.description}\n\n{s.body}"
        skill_blocks.append(block)

    injected_text = _SKILL_HEADER + "\n\n" + "\n\n---\n\n".join(skill_blocks)

    if system_prompt:
        return system_prompt + "\n\n" + injected_text, injected_names

    return injected_text, injected_names
