"""
Configuration management for TrackRat V2.

Uses Pydantic Settings for type-safe configuration with environment variable support.
"""

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings with environment variable support."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="TRACKRAT_",
        case_sensitive=False,
        # Validate even when using defaults
        validate_default=True,
        # Allow explicit env names to override prefix
        env_ignore_empty=True,
    )

    # Environment
    environment: Literal["development", "staging", "production", "testing"] = Field(
        default="development", description="Application environment"
    )
    debug: bool = Field(default=False, description="Enable debug mode")

    def model_post_init(self, __context: Any) -> None:
        """Post-init to set debug mode based on environment."""
        if self.environment == "development":
            object.__setattr__(self, "debug", True)

    # API Settings
    api_host: str = Field(default="0.0.0.0", description="API host to bind to")
    api_port: int = Field(
        default=8000, description="API port to bind to", ge=1, le=65535
    )

    # Database
    database_url: str = Field(
        description="PostgreSQL database connection URL (required, set via TRACKRAT_DATABASE_URL env var)",
    )

    # NJ Transit API
    njt_api_url: str = Field(
        default="https://raildata.njtransit.com/api",
        description="NJ Transit API base URL",
    )
    njt_api_token: str = Field(default="", description="NJ Transit API token")

    # WMATA API
    wmata_api_key: str = Field(default="", description="WMATA developer API key")

    @field_validator("njt_api_token", mode="before")
    @classmethod
    def load_njt_token_from_file(cls, v: str) -> str:
        """Load NJT API token from env vars or .njt-token file."""
        if v:
            return v
        # Check NJT_TOKEN env var (used in CI/cloud environments)
        from_env = os.environ.get("NJT_TOKEN", "")
        if from_env:
            return from_env
        # Walk up from this file to find .njt-token in the repo root
        for parent in Path(__file__).resolve().parents:
            token_file = parent / ".njt-token"
            if token_file.is_file():
                token = token_file.read_text().strip()
                if token:
                    return token
                break
        return v

    # Metra API — prefer username/password (Basic Auth); fall back to legacy token
    metra_api_token: str = Field(
        default="", description="Metra GTFS-RT API token (legacy query-param auth)"
    )
    metra_api_username: str = Field(
        default="", description="Metra GTFS-RT API username (HTTP Basic Auth)"
    )
    metra_api_password: str = Field(
        default="", description="Metra GTFS-RT API password (HTTP Basic Auth)"
    )

    @field_validator("metra_api_token", mode="before")
    @classmethod
    def load_metra_api_token(cls, v: str) -> str:
        """Load Metra API token from env vars."""
        if v:
            return v
        return os.environ.get("METRA_API_TOKEN", "")

    @field_validator("metra_api_username", mode="before")
    @classmethod
    def load_metra_api_username(cls, v: str) -> str:
        """Load Metra API username from env vars."""
        if v:
            return v
        return os.environ.get("METRA_API_USERNAME", "")

    @field_validator("metra_api_password", mode="before")
    @classmethod
    def load_metra_api_password(cls, v: str) -> str:
        """Load Metra API password from env vars."""
        if v:
            return v
        return os.environ.get("METRA_API_PASSWORD", "")

    # MBTA API
    mbta_api_key: str = Field(default="", description="MBTA API key")

    @field_validator("mbta_api_key", mode="before")
    @classmethod
    def load_mbta_api_key(cls, v: str) -> str:
        """Load MBTA API key from env vars."""
        if v:
            return v
        return os.environ.get("MBTA_API_KEY", "")

    # Collection Settings
    discovery_interval_minutes: int = Field(
        default=30, description="Interval between discovery runs (minutes)", ge=1
    )
    journey_update_interval_minutes: int = Field(
        default=15, description="Interval between journey updates (minutes)", ge=1
    )
    journey_update_batch_size: int = Field(
        default=100,
        description=(
            "Maximum NJT journeys refreshed per periodic-update tick. The "
            "batch is ordered oldest-updated-first over the trains currently "
            "in flight, so this bounds NJT API volume while keeping the "
            "worst-case staleness of any one train at "
            "ceil(in_flight / batch_size) ticks. That bound holds only "
            "because every refresh outcome advances `last_updated_at` and so "
            "leaves the head of the queue — including the no-upstream-data "
            "case, which would otherwise be re-selected every tick and starve "
            "the trains behind it regardless of batch size (issue #1748). "
            "Raise it if `scheduler.periodic.scheduled` logs a persistent "
            "backlog."
        ),
        ge=1,
    )
    data_staleness_seconds: int = Field(
        default=60, description="Maximum age of data before refresh (seconds)", ge=1
    )
    hot_data_staleness_seconds: int = Field(
        default=20,
        description="Maximum age of data before refresh for trains departing soon (seconds)",
        ge=5,
    )
    hot_train_window_minutes: int = Field(
        default=15,
        description="Window before departure for more frequent updates (minutes)",
        ge=1,
    )
    hot_train_update_interval_seconds: int = Field(
        default=120,
        description="Update interval for trains departing soon (seconds)",
        ge=30,
    )

    # Retention Settings
    retention_days: int = Field(
        default=60,
        description="Days to retain train journey data before cleanup (min 30)",
        ge=30,
    )
    subway_retention_days: int = Field(
        default=14,
        description=(
            "Days to retain SUBWAY journey data before cleanup. Subway is the "
            "highest-volume data source (~70% of journey storage) and is "
            "real-time / frequency-based, so old subway journeys have little "
            "analytical value and are pruned on a shorter window than other "
            "providers. Keep this >= ~3 days so the congestion/route-alert "
            "frequency baseline (a per-hour average over the trailing subway "
            "segment history, up to a 30-day window) still has samples to "
            "average."
        ),
        ge=1,
    )
    device_registration_retention_days: int = Field(
        default=90,
        description=(
            "Days since a device's last /devices/register call after which a "
            "registration with no alert subscriptions is deleted (issue #1858). "
            "iOS re-registers on every launch, so any install that is opened "
            "at all stays well inside this window."
        ),
        ge=30,
    )

    # Resource Monitoring
    data_disk_path: str = Field(
        default="/mnt/disks/data",
        description="Mount path of the persistent data disk to monitor for usage alerts",
    )

    # Validation Settings
    internal_api_url: str = Field(
        default="http://localhost:8000",
        description="Internal API URL for validation service (uses localhost in Cloud Run)",
    )
    validation_max_trains_to_verify: int = Field(
        default=20,
        description="Maximum number of missing trains to verify in detail",
        ge=1,
    )

    # Feature Flags
    use_optimized_amtrak_pattern_analysis: bool = Field(
        default=True,
        description="Use database-aggregated pattern analysis for Amtrak schedules (reduces memory usage by ~99%)",
    )
    disabled_data_sources: str = Field(
        default="",
        description=(
            "Comma-separated data_source codes to fully disable (collection, "
            "service-alert polling, GTFS refresh, and API serving), e.g. "
            "TRACKRAT_DISABLED_DATA_SOURCES=BART,WMATA,MBTA,METRA. "
            "Case-insensitive; valid values are the codes in ALL_DATA_SOURCES."
        ),
    )

    @property
    def disabled_data_source_set(self) -> set[str]:
        """Parsed, uppercased set of disabled data_source codes."""
        return {
            s.strip().upper()
            for s in self.disabled_data_sources.split(",")
            if s.strip()
        }

    def is_data_source_disabled(self, data_source: str) -> bool:
        """True if collection/serving for this data_source is turned off."""
        return data_source.upper() in self.disabled_data_source_set

    # Monitoring
    enable_metrics: bool = Field(default=True, description="Enable Prometheus metrics")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO", description="Logging level"
    )
    enable_sql_logging: bool = Field(
        default=False, description="Enable SQLAlchemy query logging"
    )

    # Backup Settings
    gcs_backup_bucket: str = Field(
        default="",
        description="GCS bucket name for database backups (empty = no backup)",
    )
    backup_interval_seconds: int = Field(
        default=300, description="Backup interval in seconds", ge=60
    )

    # APNS Settings (optional - Live Activities work without if not configured)
    # Use non-prefixed env vars for compatibility with V1 backend
    apns_team_id: str = Field(
        default_factory=lambda: os.getenv("APNS_TEAM_ID", ""),
        description="Apple Developer Team ID",
    )
    apns_key_id: str = Field(
        default_factory=lambda: os.getenv("APNS_KEY_ID", ""),
        description="APNS Auth Key ID",
    )
    apns_auth_key: str = Field(
        default_factory=lambda: os.getenv("APNS_AUTH_KEY", ""),
        description="APNS Auth Key (P8 content) - legacy environment variable approach",
    )
    apns_auth_key_path: str = Field(
        default_factory=lambda: os.getenv("APNS_AUTH_KEY_PATH", ""),
        description="Path to APNS Auth Key (P8 file) - preferred file-based approach",
    )
    apns_bundle_id: str = Field(
        default_factory=lambda: os.getenv("APNS_BUNDLE_ID", "net.trackrat.TrackRat"),
        description="iOS App Bundle ID",
    )
    apns_environment: str = Field(
        default_factory=lambda: os.getenv("APNS_ENVIRONMENT", "dev"),
        description="APNS Environment (dev for sandbox, prod for production)",
    )

    @property
    def apns_auth_key_content(self) -> str:
        """
        Get APNS auth key content, prioritizing file path over environment variable.
        Returns empty string if neither is available or file cannot be read.
        """
        # First try to load from file path if it exists
        if self.apns_auth_key_path:
            try:
                with open(self.apns_auth_key_path) as f:
                    return f.read().strip()
            except (FileNotFoundError, PermissionError, OSError):
                # Fall through to environment variable
                pass

        # Fall back to environment variable
        return self.apns_auth_key

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        """Validate and normalize PostgreSQL database URL."""
        if not v.startswith("postgresql"):
            raise ValueError(
                f"Only PostgreSQL databases are supported. Got: {v[:50]}..."
            )

        # Ensure async driver is used
        if not v.startswith("postgresql+asyncpg://"):
            v = v.replace("postgresql://", "postgresql+asyncpg://")

        return v

    @property
    def database_url_sync(self) -> str:
        """Get synchronous (psycopg2) PostgreSQL URL for Alembic and the NJT sync engine.

        The driver is explicit: SQLAlchemy 2.1 maps a bare ``postgresql://`` to
        psycopg 3, which is not installed.
        """
        return str(self.database_url).replace("+asyncpg", "+psycopg2")


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
