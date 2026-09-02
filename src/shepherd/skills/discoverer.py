"""Skill Discoverer — scan external sources, detect format, adapt, and detect duplicates.

Implements skills system v2.5 discovery mechanism.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Any

import httpx
import yaml

from .loader import Skill, SkillLoader


class SkillFormat(Enum):
    STANDARD = auto()
    ADAPTABLE = auto()
    UNUSABLE = auto()


class SourceType(Enum):
    CLAWHUB = "clawhub"
    ANTHROPIC = "anthropic"
    LOCAL_PROFILE = "local"
    MANUAL_URL = "manual"


class DuplicateLevel(Enum):
    EXACT = "exact"
    SEMANTIC = "semantic"


@dataclass
class DiscoverySource:
    name: str
    source_type: SourceType
    url: str = ""
    local_path: str = ""
    enabled: bool = True


@dataclass
class SkillCandidate:
    raw_content: str = ""
    raw_name: str = ""
    source_type: SourceType = SourceType.MANUAL_URL
    source_url: str = ""
    format: SkillFormat = SkillFormat.UNUSABLE
    format_issues: list[str] = field(default_factory=list)
    adapted_name: str = ""
    adapted_frontmatter: dict[str, Any] = field(default_factory=dict)
    adapted_body: str = ""
    skill: Skill | None = None


@dataclass
class DuplicationReport:
    duplicate: bool = False
    level: DuplicateLevel | None = None
    similar_skills: list[str] = field(default_factory=list)
    similarity_scores: dict[str, float] = field(default_factory=dict)
    recommendation: str = ""


@dataclass
class DiscoveryReport:
    source_name: str = ""
    source_url: str = ""
    total_found: int = 0
    standard: int = 0
    adaptable: int = 0
    unusable: int = 0
    duplicates: int = 0
    candidates: list[SkillCandidate] = field(default_factory=list)
    duplication_reports: dict[str, DuplicationReport] = field(default_factory=dict)
    recommendations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"## Discovery Report: {self.source_name}",
            f"Source: {self.source_url}",
            f"Found: {self.total_found} total",
            f"  Standard: {self.standard}",
            f"  Adaptable: {self.adaptable}",
            f"  Unusable: {self.unusable}",
            f"  Duplicates: {self.duplicates}",
        ]
        if self.recommendations:
            lines.append("\n### Recommendations")
            for r in self.recommendations:
                lines.append(f"- {r}")
        if self.errors:
            lines.append("\n### Errors")
            for e in self.errors:
                lines.append(f"- {e}")
        if self.candidates:
            lines.append("\n### Candidates")
            for c in self.candidates:
                status = "OK" if c.format == SkillFormat.STANDARD else (
                    "FIX" if c.format == SkillFormat.ADAPTABLE else "BAD"
                )
                name = c.adapted_name or c.raw_name or "(unnamed)"
                lines.append(f"- {status} {name} ({c.format.name})")
        return "\n".join(lines)


# Source scanners
async def _fetch_text(client, url):
    try:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        return resp.text
    except Exception:
        return None


async def _fetch_json(client, url):
    try:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


async def _scan_github_dir(client, owner, repo, branch):
    candidates = []
    api_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    tree = await _fetch_json(client, api_url)
    if tree is None:
        return candidates
    for item in tree.get("tree", []):
        path_str = item.get("path", "")
        if not path_str.endswith("SKILL.md"):
            continue
        parts = path_str.split("/")
        parent_dir = parts[-2] if len(parts) >= 2 else ""
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path_str}"
        content = await _fetch_text(client, raw_url)
        if content:
            candidates.append(_make_candidate(parent_dir, content, SourceType.ANTHROPIC, raw_url))
    return candidates


async def scan_clawhub(client):
    candidates = await _scan_github_dir(client, "claw-hub", "skills", "main")
    for c in candidates:
        c.source_type = SourceType.CLAWHUB
    return candidates


async def scan_anthropic_skills(client):
    return await _scan_github_dir(client, "anthropics", "skills", "main")


def scan_local_profiles(profiles_dir):
    candidates = []
    base = Path(profiles_dir)
    if not base.is_dir():
        return candidates
    for skill_md in sorted(base.rglob("SKILL.md")):
        try:
            content = skill_md.read_text(encoding="utf-8")
        except Exception:
            continue
        parent = skill_md.parent
        name = parent.name
        if "src/shepherd/skills" in str(parent):
            continue
        candidates.append(_make_candidate(name, content, SourceType.LOCAL_PROFILE, str(skill_md)))
    return candidates


def _make_candidate(name, content, source_type, source_url):
    return SkillCandidate(raw_name=name, raw_content=content, source_type=source_type, source_url=source_url)


# Format detector
class SkillFormatDetector:
    _MIN_DESC_LEN = 10
    _SKILL_HINTS = re.compile(r"(skill|usage|description|instruction|when\s+to\s+use|how\s+to|workflow)", re.IGNORECASE)

    def detect(self, candidate):
        content = candidate.raw_content
        issues = []
        fm_dict, body = self._split_frontmatter(content)
        has_valid_name = False
        has_valid_desc = False
        name_from_fm = ""
        if fm_dict is not None and isinstance(fm_dict, dict):
            name_from_fm = str(fm_dict.get("name", "")).strip()
            desc = str(fm_dict.get("description", "")).strip()
            has_valid_name = bool(name_from_fm) and self._validate_name(name_from_fm)
            has_valid_desc = len(desc) >= self._MIN_DESC_LEN
        else:
            issues.append("Missing YAML frontmatter")
        body_stripped = body.strip() if body else ""
        has_body = len(body_stripped) >= 20
        has_hints = bool(self._SKILL_HINTS.search(content))
        if fm_dict is not None and has_valid_name and has_valid_desc and has_body:
            candidate.format = SkillFormat.STANDARD
            return SkillFormat.STANDARD
        if has_body or has_hints:
            if not has_valid_name:
                issues.append("Missing valid skill name" if not name_from_fm else f"Bad name: {name_from_fm}")
            if not has_valid_desc:
                issues.append("Description too short or missing")
            if not has_body:
                issues.append("Body too short")
            candidate.format = SkillFormat.ADAPTABLE
            candidate.format_issues = issues
            return SkillFormat.ADAPTABLE
        issues.append("No recognizable skill content")
        candidate.format = SkillFormat.UNUSABLE
        candidate.format_issues = issues
        return SkillFormat.UNUSABLE

    @staticmethod
    def _split_frontmatter(raw):
        if not raw.startswith("---"):
            return None, raw
        parts = raw.split("---", 2)
        if len(parts) < 3:
            return None, raw
        try:
            fm = yaml.safe_load(parts[1].strip()) or {}
        except yaml.YAMLError:
            return None, raw
        return fm, parts[2].strip()

    @staticmethod
    def _validate_name(name):
        if not name or len(name) > 64:
            return False
        if name.startswith("-") or name.endswith("-"):
            return False
        if "--" in name:
            return False
        return bool(re.match(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$", name))


# Adapter
class SkillAdapter:
    _STOP_WORDS = frozenset({
        "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
        "of", "with", "by", "from", "is", "are", "was", "were", "be", "been",
        "this", "that", "it", "its", "use", "using", "can", "will", "should",
    })

    def adapt(self, candidate, *, source_url="", source_type="adapted"):
        content = candidate.raw_content
        fm_dict, body = SkillFormatDetector._split_frontmatter(content)
        name = self._normalize_name(candidate.raw_name, fm_dict.get("name", "") if fm_dict and isinstance(fm_dict, dict) else "", body)
        candidate.adapted_name = name
        desc = self._generate_description(fm_dict.get("description", "") if fm_dict and isinstance(fm_dict, dict) else "", body, name)
        existing_fm = fm_dict if isinstance(fm_dict, dict) else {}
        frontmatter = {"name": name, "description": desc}
        for key in ("license", "compatibility"):
            if existing_fm.get(key):
                frontmatter[key] = existing_fm[key]
        metadata = existing_fm.get("metadata", {})
        if isinstance(metadata, dict):
            metadata = dict(metadata)
        metadata["source"] = source_url
        metadata["source_type"] = source_type
        clean_body = self._strip_triggers(body)
        if len(desc) < 50:
            desc = self._enhance_description(desc, clean_body, name)
        frontmatter["description"] = desc
        frontmatter["metadata"] = metadata
        candidate.adapted_frontmatter = frontmatter
        candidate.adapted_body = clean_body
        candidate.skill = self._make_skill(name, frontmatter, clean_body, source_url)
        return candidate

    def _normalize_name(self, raw_name, fm_name, body):
        name = fm_name.strip() if fm_name else raw_name.strip()
        if not name:
            words = re.findall(r"\b[a-zA-Z]{3,}\b", body)
            meaningful = [w for w in words if w.lower() not in self._STOP_WORDS]
            name = "-".join(meaningful[:5]) if meaningful else "imported-skill"
        if name.endswith(".md"):
            name = name[:-3]
        name = re.sub(r"[_\s]+", "-", name.lower())
        name = re.sub(r"[^a-z0-9-]", "", name)
        name = name.strip("-")
        while "--" in name:
            name = name.replace("--", "-")
        if len(name) > 64:
            name = name[:64].rstrip("-")
        return name or "imported-skill"

    def _generate_description(self, fm_desc, body, name):
        desc = fm_desc.strip()
        if desc and len(desc) >= 10:
            return desc
        paragraphs = [p.strip() for p in body.split("\n\n") if p.strip()]
        for p in paragraphs:
            p_clean = re.sub(r"^#+\s*", "", p).strip()
            if len(p_clean) >= 30:
                return p_clean[:197] + "..." if len(p_clean) > 200 else p_clean
        return f"Imported skill '{name}'."

    def _enhance_description(self, desc, body, name):
        if len(desc) >= 80:
            return desc
        keywords = set()
        for match in re.finditer(r"\b[a-zA-Z]{4,}\b", body.lower()):
            word = match.group()
            if word not in self._STOP_WORDS:
                keywords.add(word)
        sorted_kw = sorted(keywords, key=len, reverse=True)[:5]
        return f"{desc} (Keywords: {', '.join(sorted_kw)})" if sorted_kw else desc

    def _strip_triggers(self, body):
        lines = body.split("\n")
        filtered = []
        in_triggers = False
        for line in lines:
            if re.match(r"^#+\s*(trigger|activation|when\s*to)", line, re.IGNORECASE):
                in_triggers = True
                continue
            if in_triggers and re.match(r"^#+\s", line):
                in_triggers = False
            if in_triggers:
                continue
            filtered.append(line)
        return "\n".join(filtered)

    @staticmethod
    def _make_skill(name, fm, body, source_url):
        return Skill(name=name, description=fm.get("description", ""), location=Path(), body=body, license=fm.get("license"), compatibility=fm.get("compatibility"), metadata=fm.get("metadata", {}))


# Duplication detector
class SkillDuplicationDetector:
    def __init__(self, threshold=0.8):
        self._threshold = threshold

    async def check(self, candidate, existing, *, llm_evaluate=None):
        report = DuplicationReport()
        target_name = candidate.adapted_name or candidate.raw_name
        for skill in existing:
            if skill.name == target_name:
                report.duplicate = True
                report.level = DuplicateLevel.EXACT
                report.similar_skills = [skill.name]
                return report
        if llm_evaluate and existing:
            target_desc = candidate.adapted_frontmatter.get("description", "") if candidate.adapted_frontmatter else ""
            if not target_desc and candidate.skill:
                target_desc = candidate.skill.description
            if target_desc:
                for skill in existing:
                    if not skill.description:
                        continue
                    try:
                        score = await llm_evaluate(target_desc, skill.description)
                    except Exception:
                        continue
                    if score >= 0.6:
                        report.similar_skills.append(skill.name)
                        report.similarity_scores[skill.name] = score
                        if score >= self._threshold:
                            report.duplicate = True
                            report.level = DuplicateLevel.SEMANTIC
        return report


# Main discoverer
class SkillDiscoverer:
    def __init__(self, loader, *, threshold=0.8, client=None):
        self._loader = loader
        self._detector = SkillFormatDetector()
        self._adapter = SkillAdapter()
        self._dup_checker = SkillDuplicationDetector(threshold=threshold)
        self._client = client

    @property
    def _http(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client

    async def scan_source(self, source, *, llm_evaluate=None):
        report = DiscoveryReport(source_name=source.name, source_url=source.url or source.local_path)
        try:
            if source.source_type == SourceType.CLAWHUB:
                candidates = await scan_clawhub(self._http)
            elif source.source_type == SourceType.ANTHROPIC:
                candidates = await scan_anthropic_skills(self._http)
            elif source.source_type == SourceType.LOCAL_PROFILE:
                candidates = scan_local_profiles(source.local_path)
            else:
                report.errors.append(f"Unknown source type: {source.source_type}")
                return report
        except Exception as exc:
            report.errors.append(f"Scan error: {exc}")
            return report
        report.total_found = len(candidates)
        existing = self._loader.list_skills()
        for candidate in candidates:
            fmt = self._detector.detect(candidate)
            if fmt == SkillFormat.STANDARD:
                report.standard += 1
            elif fmt == SkillFormat.ADAPTABLE:
                report.adaptable += 1
            else:
                report.unusable += 1
            if candidate.format == SkillFormat.UNUSABLE:
                continue
            if candidate.format == SkillFormat.ADAPTABLE:
                self._adapter.adapt(candidate, source_url=candidate.source_url, source_type="adapted")
            elif candidate.format == SkillFormat.STANDARD:
                fm_dict, body = SkillFormatDetector._split_frontmatter(candidate.raw_content)
                if fm_dict and isinstance(fm_dict, dict):
                    candidate.adapted_name = str(fm_dict.get("name", "")).strip()
                    candidate.adapted_frontmatter = dict(fm_dict)
                    candidate.adapted_body = body
                    candidate.skill = SkillAdapter._make_skill(candidate.adapted_name, candidate.adapted_frontmatter, body, candidate.source_url)
            dup_report = await self._dup_checker.check(candidate, existing, llm_evaluate=llm_evaluate)
            if dup_report.duplicate:
                report.duplicates += 1
            report.duplication_reports[candidate.adapted_name or candidate.raw_name] = dup_report
            report.candidates.append(candidate)
        report.recommendations = self._generate_recommendations(report)
        return report

    def scan_local(self, profiles_dir):
        source = DiscoverySource(name="local-profiles", source_type=SourceType.LOCAL_PROFILE, local_path=str(profiles_dir))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        return loop.run_until_complete(self.scan_source(source))

    def _generate_recommendations(self, report):
        recs = []
        for candidate in report.candidates:
            name = candidate.adapted_name or candidate.raw_name
            if candidate.format == SkillFormat.UNUSABLE:
                recs.append(f"SKIP: {name} (unusable)")
            else:
                dup = report.duplication_reports.get(name)
                if dup and dup.duplicate:
                    recs.append(f"DUPLICATE: {name}")
                elif candidate.format == SkillFormat.STANDARD:
                    recs.append(f"IMPORT: {name} (standard)")
                else:
                    recs.append(f"ADAPT: {name}")
        return recs


def build_default_sources():
    return [
        DiscoverySource(name="clawhub", source_type=SourceType.CLAWHUB, url="https://clawhub.io"),
        DiscoverySource(name="anthropic-skills", source_type=SourceType.ANTHROPIC, url="https://github.com/anthropics/skills"),
    ]


async def discover_all(loader, *, profiles_dir=None, llm_evaluate=None, threshold=0.8):
    discoverer = SkillDiscoverer(loader, threshold=threshold)
    reports = []
    for source in build_default_sources():
        reports.append(await discoverer.scan_source(source, llm_evaluate=llm_evaluate))
    if profiles_dir:
        reports.append(await discoverer.scan_source(
            DiscoverySource(name="local-profiles", source_type=SourceType.LOCAL_PROFILE, local_path=profiles_dir),
            llm_evaluate=llm_evaluate,
        ))
    return reports
