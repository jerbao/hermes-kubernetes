"""Profiles for the roles; neutral names, since AEGIS_BOTS is what ties a profile to a role."""
import os

ROLES = {"reviewer": "reviewer-bot", "tester": "tester-bot", "tester-background": "tester-bg-bot",
         "research": "research-bot", "acceptance": "acceptance-bot", "security": "security-bot"}
os.environ["AEGIS_BOTS"] = ",".join(f"{r}={p}" for r, p in ROLES.items())
