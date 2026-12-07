import os
from enum import Enum
from pathlib import Path

import pydantic
import yaml
from rich.console import Console

from actual import Actual

console = Console()


def default_config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "actualpy" / "config.yaml"


def default_cache_path() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "actualpy"


class OutputType(Enum):
    table = "table"
    json = "json"


class State(pydantic.BaseModel):
    output: OutputType = pydantic.Field(OutputType.table, alias="defaultOutput", description="Default output for CLI.")


class BudgetConfig(pydantic.BaseModel):
    url: str = pydantic.Field(..., description="")
    password: str = pydantic.Field(..., description="")
    file_id: str = pydantic.Field(..., alias="fileId")
    encryption_password: str | None = pydantic.Field(None, alias="encryptionPassword")

    model_config = pydantic.ConfigDict(populate_by_name=True)


class Config(pydantic.BaseModel):
    default_context: str = pydantic.Field("", alias="defaultContext", description="Default budget context for CLI.")
    budgets: dict[str, BudgetConfig] = pydantic.Field(
        default_factory=dict, description="Dict of configured budgets on CLI."
    )

    def save(self) -> None:
        """Saves the current configuration to a file."""
        config_path = default_config_path()
        os.makedirs(config_path.parent, exist_ok=True)
        os.makedirs(default_cache_path(), exist_ok=True)
        with open(config_path, "w") as file:
            yaml.dump(self.model_dump(by_alias=True), file)

    @classmethod
    def load(cls) -> "Config":
        """Load the configuration file. Falls back to the legacy path, or creates a basic config if none exists."""
        config_path = default_config_path()
        if not config_path.exists():
            legacy_path = Path.home() / ".actualpy" / "config.yaml"
            if legacy_path.exists():
                with open(legacy_path) as file:
                    return cls.model_validate(yaml.safe_load(file))
            console.print(f"[yellow]Config file not found at '{config_path}'! Creating a new one...[/yellow]")
            # Create a basic config with default values
            default_config = cls()
            default_config.save()
            return default_config
        else:
            with open(config_path) as file:
                config = yaml.safe_load(file)
                return cls.model_validate(config)

    def actual(self) -> Actual:
        context = self.default_context
        budget_config = self.budgets.get(context)
        if not budget_config:
            raise ValueError(f"Could not find budget with context '{context}'")
        return Actual(
            budget_config.url,
            password=budget_config.password,
            file=budget_config.file_id,
            encryption_password=budget_config.encryption_password,
            data_dir=default_cache_path() / context,
        )
