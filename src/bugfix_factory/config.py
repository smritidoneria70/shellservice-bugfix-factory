"""Configuration for the ShellServices bug-fix factory.

Loads config/config.yaml plus environment variables. The Azure DevOps PAT
(if used at all) is read ONLY from AZDO_PAT, matching the existing
shellservices-cleanup-factory's safety model. Never written to disk.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "config.yaml"


@dataclass(frozen=True)
class AzureDevOpsConfig:
    organization: str
    project: str
    repository: str
    default_branch: str
    base_url: str
    api_version: str
    # WIQL fragment identifying a "pick this bug up" work item. Kept as
    # explicit, inspectable config rather than hard-coded, since the exact
    # tag/project combination was validated against real data before use.
    pickup_wiql: str


@dataclass(frozen=True)
class SafetyConfig:
    write_enabled: bool = False
    draft_pr_only: bool = True


@dataclass(frozen=True)
class CopilotCliConfig:
    # Resolved via `shutil.which` if blank (so this works on any machine
    # where `copilot` is already on PATH, as confirmed on this one).
    executable: str = ""
    model: str = ""
    reasoning_effort: str = ""
    # Hard per-stage ceiling so one stage cannot spend unboundedly.
    max_ai_credits: int = 0
    timeout_seconds: int = 1800


@dataclass(frozen=True)
class CodingConfig:
    shellservices_checkout_path: str = ""
    worktree_root: str = "C:\\bugfix-worktrees"
    branch_prefix: str = "bff/bugfix"
    build_command: list[str] = field(default_factory=lambda: ["dotnet", "build"])


@dataclass(frozen=True)
class OrchestratorConfig:
    max_parallel_bugs: int = 3
    poll_interval_seconds: int = 60
    always_authorize: bool = True


@dataclass(frozen=True)
class Settings:
    azure_devops: AzureDevOpsConfig
    safety: SafetyConfig
    copilot: CopilotCliConfig
    coding: CodingConfig
    orchestrator: OrchestratorConfig
    pat: str | None = field(repr=False, default=None)


def load_settings(config_path: Path | str | None = None) -> Settings:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    ado_raw = raw.get("azure_devops", {})
    ado = AzureDevOpsConfig(
        organization=ado_raw["organization"],
        project=ado_raw["project"],
        repository=ado_raw["repository"],
        default_branch=ado_raw.get("default_branch", "master"),
        base_url=ado_raw.get("base_url", "https://dev.azure.com"),
        api_version=ado_raw.get("api_version", "7.1"),
        pickup_wiql=ado_raw["pickup_wiql"],
    )

    safety_raw = raw.get("safety", {})
    safety = SafetyConfig(
        write_enabled=bool(safety_raw.get("write_enabled", False)),
        draft_pr_only=bool(safety_raw.get("draft_pr_only", True)),
    )

    copilot_raw = raw.get("copilot", {})
    copilot = CopilotCliConfig(
        executable=copilot_raw.get("executable", ""),
        model=copilot_raw.get("model", ""),
        reasoning_effort=copilot_raw.get("reasoning_effort", ""),
        max_ai_credits=int(copilot_raw.get("max_ai_credits", 0)),
        timeout_seconds=int(copilot_raw.get("timeout_seconds", 1800)),
    )

    coding_raw = raw.get("coding", {})
    coding = CodingConfig(
        shellservices_checkout_path=(
            os.environ.get("BFF_SHELLSERVICES_CHECKOUT_PATH")
            or coding_raw.get("shellservices_checkout_path", "")
        ),
        worktree_root=coding_raw.get("worktree_root", "C:\\bugfix-worktrees"),
        branch_prefix=coding_raw.get("branch_prefix", "bff/bugfix"),
        build_command=list(coding_raw.get("build_command", ["dotnet", "build"])),
    )

    orch_raw = raw.get("orchestrator", {})
    orchestrator = OrchestratorConfig(
        max_parallel_bugs=int(orch_raw.get("max_parallel_bugs", 3)),
        poll_interval_seconds=int(orch_raw.get("poll_interval_seconds", 60)),
        always_authorize=bool(orch_raw.get("always_authorize", True)),
    )

    pat = os.environ.get("AZDO_PAT")

    return Settings(azure_devops=ado, safety=safety, copilot=copilot, coding=coding,
                    orchestrator=orchestrator, pat=pat)
