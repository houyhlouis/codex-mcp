"""Offline development surfaces. No registration, public aliases or dispatch."""

from dataclasses import dataclass
import re

from scripts.quality.plan import FACTORS
from scripts.quality.scores import canonical, parse
from scripts.routing.v4 import mapping

# Keep selector changes independent of spelling. The second alternatives
# change one thing relative to the complete proposal, never to each other.
EXPLICIT = ("state-detail", "register", "explicit-mode", "explicit-refresh", "inbox")
PROPOSAL = frozenset((*FACTORS, *EXPLICIT))
VARIANTS = {"repaired": frozenset(), **{k: frozenset({k}) for k in (*FACTORS, *EXPLICIT)},
            "candidate": PROPOSAL, "separate-fork": PROPOSAL - {"fork-consolidation"},
            "models-skills": PROPOSAL | {"models-skills"}, "parent-answer": PROPOSAL | {"parent-answer"}}
AGAINST_E = {"separate-fork", "models-skills", "parent-answer"}
LINK = re.compile(r"\bcodex_[a-z_]+\b")
EXAMPLE = re.compile(r"\b(codex_[a-z_]+) (\{.*\})$", re.M)
MODEL_TOOLS = {"models": "codex_list_models", "skills": "codex_list_skills"}


@dataclass(frozen=True)
class Design:
    label: str

    def __contains__(self, factor):
        return factor in VARIANTS[self.label]

    def name(self, old):
        if old == "codex_fork" and "fork-consolidation" not in self:
            return old
        return mapping.NAMES.get(old, old) if "vocabulary" in self else old

    def _translated(self, old):
        factor = {"codex_status": "inbox", "codex_projects": "register", "codex_events": "wait-split",
                  "codex_get": "state-detail", "codex_send": "explicit-mode", "codex_subagents": "explicit-refresh",
                  "codex_fork": "fork-consolidation", "codex_settings": "settings-read",
                  "codex_options": "discovery-scope"}
        return factor.get(old) in self

    def propose(self, call):
        """Map a known repair call. Explicitly preserve the old default on migration."""
        old, args = call["tool"], dict(call["arguments"])
        name = self.name(old)
        if self._translated(old):
            public = mapping.propose(call)
            name = self.name(mapping._REVERSE[public["tool"]]) if public["tool"] != "codex_wait" else "codex_wait"
            args = public["arguments"]
        if old == "codex_options" and "models-skills" in self and "kind" in args:
            name = MODEL_TOOLS[args.pop("kind")]
        if old == "codex_respond" and "parent-answer" in self and "text" in args.get("response", {}):
            name = "codex_answer_parent"
        return {"tool": name, "arguments": args}

    def project(self, call):
        """Project a schema-validated treatment call back onto the same fixture operation."""
        name, args = call["tool"], dict(call["arguments"])
        if name == "codex_wait":
            return mapping.project(call)
        if name in MODEL_TOOLS.values():
            kind, = [k for k, n in MODEL_TOOLS.items() if n == name]
            return {"tool": "codex_options", "arguments": {**args, "kind": kind}}
        if name == "codex_answer_parent":
            return {"tool": "codex_respond", "arguments": args}
        old = mapping._REVERSE.get(name, name) if "vocabulary" in self else name
        moved = (old == "codex_get" and args.get("view") in ("settings", "capabilities")
                 or old == "codex_organize" and args.get("action") == "fork")
        if moved or self._translated(old):
            return mapping.project({"tool": mapping.NAMES[old], "arguments": args})
        return {"tool": old, "arguments": args}

    def target(self, cid, route):
        """Target for a frozen public development prompt, before any catalog ranking."""
        from scripts.routing.v4.gold import CASES

        if "inbox" in self and CASES[cid]["rule"] == "health_inbox":
            return self.name("codex_status")
        return self.propose(route)["tool"]

    def guidance(self, text):
        """Only for authored catalog text, never for payloads or arbitrary result strings."""
        if "models-skills" in self:
            text = text.replace("codex_options enabled_skills", "codex_list_skills enabled_skills")
            text = text.replace("codex_options model", "codex_list_models model")
            text = text.replace("codex_options and", "codex_list_models, codex_list_skills and")
        return LINK.sub(lambda m: self.name(m[0]), text)

    def instructions(self, text):
        def example(match):
            public = self.propose({"tool": match[1], "arguments": parse(match[2])})
            # Preserve object order for every unaffected example.
            from scripts.audit_v050.capture import compact
            return public["tool"] + " " + compact(public["arguments"]).decode()

        return self.guidance(EXAMPLE.sub(example, text))

    def source(self, profile, tools, text, parent_sha):
        from scripts.quality.scores import PROTOCOL, digest

        return {"format": "redesign-diagnostic-v1", "release_eligible": False, "profile": profile,
                "protocol": PROTOCOL, "factors": sorted(VARIANTS[self.label]), "variant": self.label,
                "repair_manifest_sha256": parent_sha, "catalog_sha256": digest(canonical({"tools": tools})),
                "instructions_sha256": digest(text.encode())}
