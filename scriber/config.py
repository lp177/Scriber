"""Configuration management for Scriber.

Settings are resolved by layering, in increasing precedence: built-in
defaults, process environment variables, and the .env file. The module
exposes a singleton ``manager`` (created via :func:`init`) that the bot,
web and AI components share; :func:`get` returns the current snapshot.

Summary providers form an ordered failover list. Each provider is described
by an indexed block of keys — ``SUMMARY_PROVIDER_1`` / ``SUMMARY_API_KEY_1``
/ ``SUMMARY_MODEL_1`` / ``SUMMARY_MEMORY_MODEL_1`` / ``SUMMARY_BASE_URL_1``,
``..._2`` and so on. Providers are tried in ascending index order until one
succeeds. ``SUMMARY_MEMORY_MODEL_<n>`` is the (cheaper) model the same
provider uses for the per-participant memory refresh; when empty, the
provider's summary model is used. The legacy single provider keys
(``SUMMARY_PROVIDER`` without an index, etc.) are still honored as provider 1
for backwards compatibility.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import pathlib
import re
import secrets
import shutil
import tempfile
from urllib.parse import urlparse

from dotenv import dotenv_values, set_key

log = logging.getLogger(__name__)

# Fixed (non-provider) keys with their defaults. Insertion order = display order.
FIXED_DEFAULTS: dict[str, str] = {
    "DISCORD_TOKEN": "",
    "DISCORD_GUILD_ID": "",
    # Gradium when its key is set; local Whisper otherwise (and on any failure).
    "TRANSCRIBE_ENGINE": "gradium",
    "WHISPER_MODEL": "base",
    "WHISPER_LANGUAGE": "auto",
    "WHISPER_DEVICE": "cpu",
    "WHISPER_COMPUTE_TYPE": "int8",
    "AUDIO_KEEP": "true",
    "AUDIO_RETENTION_DAYS": "30",
    "VOXTRAL_API_KEY": "",
    "VOXTRAL_MODEL": "voxtral-mini-latest",
    "VOXTRAL_BASE_URL": "https://api.mistral.ai",
    "ELEVENLABS_API_KEY": "",
    "ELEVENLABS_MODEL": "scribe_v2",
    "ELEVENLABS_BASE_URL": "https://api.elevenlabs.io",
    "GOOGLE_SPEECH_API_KEY": "",
    "GOOGLE_SPEECH_PROJECT": "",
    "GOOGLE_SPEECH_LOCATION": "eu",
    "GOOGLE_SPEECH_MODEL": "chirp_3",
    # One key, or several separated by commas: tried in order (scriber.gradium).
    "GRADIUM_API_KEY": "",
    "GRADIUM_MODEL": "default",
    "GRADIUM_BASE_URL": "https://api.gradium.ai/api",
    # Reading dashboard chat messages aloud in the voice channel: "voxtral"
    # (Voxtral TTS with the Voxtral key, TTS_MODEL + TTS_VOICE) or "gradium"
    # (Gradium TTS with the Gradium key, GRADIUM_TTS_VOICE).
    "TTS_PROVIDER": "gradium",
    "TTS_MODEL": "voxtral-mini-tts-3-0",
    "TTS_VOICE": "voice_478",
    "GRADIUM_TTS_VOICE": "Bla6SbVMczYnOhfK",
    "ADMIN_USERNAME": "admin",
    "ADMIN_PASSWORD": "change-me",
    "WEB_HOST": "0.0.0.0",
    "WEB_PORT": "8080",
    "WEB_SECRET": "",
    "MCP_ENABLED": "true",
    "MCP_HOST": "0.0.0.0",
    "MCP_PORT": "8081",
    "SCRIBER_DATA_DIR": "./data",
    # JSON object overriding/extending the built-in per-model price table used
    # for the dashboard's cost estimates (see scriber.summary.pricing).
    "MODEL_PRICING": "",
    # Security e-mail alerts (see scriber.alerts). Deliberately NOT editable
    # from the dashboard: whoever hijacks it must not be able to silence or
    # redirect the alerts about what they do there.
    "ALERT_EMAIL_TO": "",
    "SMTP_HOST": "",
    "SMTP_PORT": "587",
    "SMTP_SECURITY": "starttls",
    "SMTP_USERNAME": "",
    "SMTP_PASSWORD": "",
    "SMTP_FROM": "",
}

# Values accepted as "on" for boolean keys (MCP_ENABLED).
_TRUE_VALUES: set[str] = {"1", "true", "yes", "on"}

# Fixed keys the admin dashboard may change.
FIXED_EDITABLE_KEYS: set[str] = {
    "TRANSCRIBE_ENGINE",
    "WHISPER_MODEL",
    "WHISPER_LANGUAGE",
    "AUDIO_KEEP",
    "AUDIO_RETENTION_DAYS",
    "VOXTRAL_API_KEY",
    "VOXTRAL_MODEL",
    "VOXTRAL_BASE_URL",
    "ELEVENLABS_API_KEY",
    "ELEVENLABS_MODEL",
    "ELEVENLABS_BASE_URL",
    "GOOGLE_SPEECH_API_KEY",
    "GOOGLE_SPEECH_PROJECT",
    "GOOGLE_SPEECH_LOCATION",
    "GOOGLE_SPEECH_MODEL",
    "GRADIUM_API_KEY",
    "GRADIUM_MODEL",
    "GRADIUM_BASE_URL",
    "TTS_PROVIDER",
    "TTS_MODEL",
    "TTS_VOICE",
    "GRADIUM_TTS_VOICE",
    "ADMIN_USERNAME",
    "ADMIN_PASSWORD",
}

# Fixed keys whose values must never be displayed in clear text.
FIXED_SECRET_KEYS: set[str] = {
    "DISCORD_TOKEN",
    "ADMIN_PASSWORD",
    "WEB_SECRET",
    "VOXTRAL_API_KEY",
    "ELEVENLABS_API_KEY",
    "GOOGLE_SPEECH_API_KEY",
    "GRADIUM_API_KEY",
    "SMTP_PASSWORD",
}

# Keys deciding WHERE a stored API key is sent, mapped to that API key. Changing
# one from the dashboard requires re-entering the key in the same save, so a
# hijacked dashboard cannot point a provider at its own server and collect the
# stored key (and the transcripts) on the next request. Indexed
# ``SUMMARY_BASE_URL_<n>`` keys follow the same rule (see endpoint_key_for).
_ENDPOINT_KEYS: dict[str, str] = {
    "SUMMARY_BASE_URL": "SUMMARY_API_KEY",
    "VOXTRAL_BASE_URL": "VOXTRAL_API_KEY",
    "ELEVENLABS_BASE_URL": "ELEVENLABS_API_KEY",
    "GRADIUM_BASE_URL": "GRADIUM_API_KEY",
    # Becomes part of the Google endpoint's host name.
    "GOOGLE_SPEECH_LOCATION": "GOOGLE_SPEECH_API_KEY",
}

#: A Google Speech location ("eu", "us", "global", "europe-west4"…): it is
#: spliced into the endpoint host name, so nothing else may get through.
GOOGLE_LOCATION_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# The five suffixes that make up one summary provider block.
PROVIDER_ATTRS: tuple[str, ...] = ("PROVIDER", "API_KEY", "MODEL", "MEMORY_MODEL", "BASE_URL")
# Matches an indexed provider key, e.g. ``SUMMARY_BASE_URL_2``.
_PROVIDER_KEY_RE = re.compile(
    r"^SUMMARY_(PROVIDER|API_KEY|MODEL|MEMORY_MODEL|BASE_URL)_(\d+)$"
)
# Legacy single-provider keys (pre-list format); still honored as provider 1.
_LEGACY_KEYS: set[str] = {
    "SUMMARY_PROVIDER",
    "SUMMARY_API_KEY",
    "SUMMARY_MODEL",
    "SUMMARY_BASE_URL",
}
# Provider used when nothing at all is configured, so the app stays well-defined.
_DEFAULT_PROVIDER: dict[str, str] = {
    "PROVIDER": "anthropic",
    "API_KEY": "",
    "MODEL": "claude-opus-5-5",
    "MEMORY_MODEL": "claude-haiku-5-5",
    "BASE_URL": "https://api.anthropic.com",
}

_MASK = "********"


def is_editable(key: str) -> bool:
    """Return True if the admin dashboard is allowed to change this key."""
    return (
        key in FIXED_EDITABLE_KEYS
        or key in _LEGACY_KEYS
        or _PROVIDER_KEY_RE.match(key) is not None
    )


def endpoint_key_for(key: str) -> str | None:
    """Return the API key whose destination *key* decides, or None."""
    match = _PROVIDER_KEY_RE.match(key)
    if match is not None:
        return f"SUMMARY_API_KEY_{match.group(2)}" if match.group(1) == "BASE_URL" else None
    return _ENDPOINT_KEYS.get(key)


def is_security_sensitive(key: str) -> bool:
    """True for changes worth a security alert: secrets, endpoints, admin login, provider kind."""
    if is_secret(key) or endpoint_key_for(key) is not None:
        return True
    if key in ("ADMIN_USERNAME", "SUMMARY_PROVIDER"):
        return True
    match = _PROVIDER_KEY_RE.match(key)
    return match is not None and match.group(1) == "PROVIDER"


def is_secret(key: str) -> bool:
    """Return True if the key's value must never be displayed in clear text."""
    if key in FIXED_SECRET_KEYS or key == "SUMMARY_API_KEY":
        return True
    match = _PROVIDER_KEY_RE.match(key)
    return match is not None and match.group(1) == "API_KEY"


@dataclasses.dataclass
class ProviderConfig:
    """One summary provider in the ordered failover chain."""

    index: int
    provider: str
    api_key: str
    model: str
    base_url: str
    #: Model used for the per-participant memory refresh; empty = ``model``.
    memory_model: str = ""

    @property
    def enabled(self) -> bool:
        """A provider is tried only when it names a provider kind."""
        return bool(self.provider)

    @property
    def effective_memory_model(self) -> str:
        """The model that memory refreshes actually use (falls back to ``model``)."""
        return self.memory_model or self.model

    def model_for(self, task: str) -> str:
        """Return the model for ``task``: ``"memory"`` or anything else (summary)."""
        return self.effective_memory_model if task == "memory" else self.model

    def target_label(self, task: str = "summary") -> str:
        """Human-readable target, e.g. ``api.anthropic.com / claude-opus-5-5``."""
        netloc = urlparse(self.base_url).netloc or self.base_url or "?"
        return f"{netloc} / {self.model_for(task) or '?'}"


@dataclasses.dataclass
class SttProviderConfig:
    """Settings for one cloud speech-to-text provider (transcript regeneration)."""

    kind: str  # "voxtral" | "elevenlabs" | "google" | "gradium"
    api_key: str
    model: str
    base_url: str = ""
    project: str = ""
    location: str = ""

    @property
    def ready(self) -> bool:
        """True when enough is configured for the provider to be usable."""
        if self.kind == "google":
            return bool(self.api_key and self.project)
        return bool(self.api_key)


@dataclasses.dataclass
class AlertEmailConfig:
    """Where security alerts are e-mailed (``ALERT_EMAIL_TO`` + ``SMTP_*``)."""

    to: list[str]
    host: str
    port: int
    #: "starttls" (default, port 587), "ssl" (port 465) or "none".
    security: str
    username: str
    password: str
    sender: str

    @property
    def enabled(self) -> bool:
        """Alerts are sent only when a recipient and an SMTP host are set."""
        return bool(self.to and self.host)


@dataclasses.dataclass
class Config:
    """Immutable snapshot of the resolved configuration."""

    discord_token: str
    discord_guild_id: str
    summary_providers: list[ProviderConfig]
    #: Engine transcribing meetings live: "whisper" (local) or a cloud engine
    #: id ("voxtral" | "elevenlabs" | "google" | "gradium", the default). Cloud
    #: engines fall back to local Whisper when unconfigured or failing.
    transcribe_engine: str
    whisper_model: str
    whisper_language: str
    whisper_device: str
    whisper_compute_type: str
    audio_keep: bool
    audio_retention_days: int
    stt_providers: dict[str, SttProviderConfig]
    #: Service reading dashboard chat messages aloud: "voxtral" or "gradium";
    #: the matching entry of ``stt_providers`` gives its key and base URL.
    tts_provider: str
    #: Voxtral TTS model and voice (preset slug/id or a saved voice id).
    tts_model: str
    tts_voice: str
    #: Gradium voice id (catalog or custom voice).
    gradium_tts_voice: str
    admin_username: str
    admin_password: str
    web_host: str
    web_port: int
    web_secret: str
    mcp_enabled: bool
    mcp_host: str
    mcp_port: int
    data_dir: pathlib.Path
    #: Raw ``MODEL_PRICING`` JSON (price-table overrides), parsed lazily by
    #: :mod:`scriber.summary.pricing`.
    model_pricing: str
    alert_email: AlertEmailConfig


class ConfigManager:
    """Loads, updates and persists Scriber configuration backed by a .env file."""

    def __init__(self, env_file: str | None = None) -> None:
        """Resolve the .env file path (``SCRIBER_ENV_FILE``, default ``./.env``) and load."""
        self.env_file: str = env_file or os.environ.get("SCRIBER_ENV_FILE") or "./.env"
        self._fixed: dict[str, str] = {}
        self._config: Config = self.reload()

    @property
    def config(self) -> Config:
        """Return the most recently loaded configuration snapshot."""
        return self._config

    def _collect_sources(self) -> dict[str, str]:
        """Merge env vars then .env file for the fixed and every ``SUMMARY_*`` key.

        .env file values take precedence over process environment variables.
        ``os.environ`` is never mutated.
        """
        sources: dict[str, str] = {}
        for key, value in os.environ.items():
            if key in FIXED_DEFAULTS or key.startswith("SUMMARY_"):
                sources[key] = value
        for key, value in dotenv_values(self.env_file).items():
            if value is not None and (key in FIXED_DEFAULTS or key.startswith("SUMMARY_")):
                sources[key] = value
        return sources

    @staticmethod
    def _parse_providers(sources: dict[str, str]) -> list[ProviderConfig]:
        """Build the ordered provider list from the collected source keys."""
        indices = sorted(
            {int(match.group(2)) for key in sources if (match := _PROVIDER_KEY_RE.match(key))}
        )
        providers: list[ProviderConfig] = [
            ProviderConfig(
                index=n,
                provider=sources.get(f"SUMMARY_PROVIDER_{n}", "").strip(),
                api_key=sources.get(f"SUMMARY_API_KEY_{n}", ""),
                model=sources.get(f"SUMMARY_MODEL_{n}", "").strip(),
                base_url=sources.get(f"SUMMARY_BASE_URL_{n}", "").strip(),
                memory_model=sources.get(f"SUMMARY_MEMORY_MODEL_{n}", "").strip(),
            )
            for n in indices
        ]
        if not providers and any(key in sources for key in _LEGACY_KEYS):
            providers.append(
                ProviderConfig(
                    index=1,
                    provider=sources.get("SUMMARY_PROVIDER", "").strip(),
                    api_key=sources.get("SUMMARY_API_KEY", ""),
                    model=sources.get("SUMMARY_MODEL", "").strip(),
                    base_url=sources.get("SUMMARY_BASE_URL", "").strip(),
                )
            )
        if not providers:
            providers.append(
                ProviderConfig(
                    index=1,
                    provider=_DEFAULT_PROVIDER["PROVIDER"],
                    api_key=_DEFAULT_PROVIDER["API_KEY"],
                    model=_DEFAULT_PROVIDER["MODEL"],
                    base_url=_DEFAULT_PROVIDER["BASE_URL"],
                    memory_model=_DEFAULT_PROVIDER["MEMORY_MODEL"],
                )
            )
        return providers

    def reload(self) -> Config:
        """Re-read all sources and rebuild the configuration snapshot.

        An empty WEB_SECRET is auto-generated and persisted to the .env file.
        """
        sources = self._collect_sources()
        fixed = {key: sources.get(key, default) for key, default in FIXED_DEFAULTS.items()}

        if not fixed["WEB_SECRET"]:
            generated = secrets.token_hex(32)
            self._persist("WEB_SECRET", generated)
            fixed["WEB_SECRET"] = generated

        ports: dict[str, int] = {}
        for key in ("WEB_PORT", "MCP_PORT", "SMTP_PORT"):
            try:
                ports[key] = int(fixed[key])
            except ValueError as exc:
                raise ValueError(
                    f"{key} must be an integer, got {fixed[key]!r}"
                ) from exc

        # Retention parses leniently (the key is dashboard-editable, and a bad
        # value must not brick the whole config reload): fall back to 30 days.
        try:
            retention_days = max(0, int(fixed["AUDIO_RETENTION_DAYS"]))
        except ValueError:
            log.warning(
                "AUDIO_RETENTION_DAYS must be an integer, got %r; using 30.",
                fixed["AUDIO_RETENTION_DAYS"],
            )
            retention_days = 30

        self._fixed = fixed
        self._config = Config(
            discord_token=fixed["DISCORD_TOKEN"],
            discord_guild_id=fixed["DISCORD_GUILD_ID"],
            summary_providers=self._parse_providers(sources),
            transcribe_engine=fixed["TRANSCRIBE_ENGINE"].strip().lower()
            or FIXED_DEFAULTS["TRANSCRIBE_ENGINE"],
            whisper_model=fixed["WHISPER_MODEL"],
            whisper_language=fixed["WHISPER_LANGUAGE"],
            whisper_device=fixed["WHISPER_DEVICE"],
            whisper_compute_type=fixed["WHISPER_COMPUTE_TYPE"],
            audio_keep=fixed["AUDIO_KEEP"].strip().lower() in _TRUE_VALUES,
            audio_retention_days=retention_days,
            stt_providers={
                "voxtral": SttProviderConfig(
                    kind="voxtral",
                    api_key=fixed["VOXTRAL_API_KEY"],
                    model=fixed["VOXTRAL_MODEL"].strip(),
                    base_url=fixed["VOXTRAL_BASE_URL"].strip(),
                ),
                "elevenlabs": SttProviderConfig(
                    kind="elevenlabs",
                    api_key=fixed["ELEVENLABS_API_KEY"],
                    model=fixed["ELEVENLABS_MODEL"].strip(),
                    base_url=fixed["ELEVENLABS_BASE_URL"].strip(),
                ),
                "google": SttProviderConfig(
                    kind="google",
                    api_key=fixed["GOOGLE_SPEECH_API_KEY"],
                    model=fixed["GOOGLE_SPEECH_MODEL"].strip(),
                    project=fixed["GOOGLE_SPEECH_PROJECT"].strip(),
                    location=fixed["GOOGLE_SPEECH_LOCATION"].strip() or "eu",
                ),
                "gradium": SttProviderConfig(
                    kind="gradium",
                    api_key=fixed["GRADIUM_API_KEY"],
                    model=fixed["GRADIUM_MODEL"].strip() or FIXED_DEFAULTS["GRADIUM_MODEL"],
                    base_url=fixed["GRADIUM_BASE_URL"].strip(),
                ),
            },
            tts_provider=fixed["TTS_PROVIDER"].strip().lower() or FIXED_DEFAULTS["TTS_PROVIDER"],
            tts_model=fixed["TTS_MODEL"].strip() or FIXED_DEFAULTS["TTS_MODEL"],
            tts_voice=fixed["TTS_VOICE"].strip() or FIXED_DEFAULTS["TTS_VOICE"],
            gradium_tts_voice=fixed["GRADIUM_TTS_VOICE"].strip()
            or FIXED_DEFAULTS["GRADIUM_TTS_VOICE"],
            admin_username=fixed["ADMIN_USERNAME"],
            admin_password=fixed["ADMIN_PASSWORD"],
            web_host=fixed["WEB_HOST"],
            web_port=ports["WEB_PORT"],
            web_secret=fixed["WEB_SECRET"],
            mcp_enabled=fixed["MCP_ENABLED"].strip().lower() in _TRUE_VALUES,
            mcp_host=fixed["MCP_HOST"],
            mcp_port=ports["MCP_PORT"],
            data_dir=pathlib.Path(fixed["SCRIBER_DATA_DIR"]),
            model_pricing=fixed["MODEL_PRICING"],
            alert_email=AlertEmailConfig(
                to=[a.strip() for a in fixed["ALERT_EMAIL_TO"].split(",") if a.strip()],
                host=fixed["SMTP_HOST"].strip(),
                port=ports["SMTP_PORT"],
                security=fixed["SMTP_SECURITY"].strip().lower() or "starttls",
                username=fixed["SMTP_USERNAME"].strip(),
                password=fixed["SMTP_PASSWORD"],
                sender=fixed["SMTP_FROM"].strip() or fixed["SMTP_USERNAME"].strip(),
            ),
        )
        return self._config

    def update(self, changes: dict[str, str]) -> Config:
        """Persist editable keys to the .env file and reload.

        Accepts the fixed editable keys plus any indexed provider key
        (``SUMMARY_PROVIDER_3`` and friends), which is how the dashboard adds
        a new provider to the failover list. Raises ValueError on any other key.
        """
        invalid = {key for key in changes if not is_editable(key)}
        if invalid:
            raise ValueError(
                "Non-editable configuration key(s): " + ", ".join(sorted(invalid))
            )
        self.check_endpoint_changes(changes)
        for key, value in changes.items():
            self._persist(key, str(value))
        return self.reload()

    def current_value(self, key: str) -> str:
        """The effective value of *key*, provider keys included (legacy = provider 1)."""
        match = _PROVIDER_KEY_RE.match(key)
        if match is not None or key in _LEGACY_KEYS:
            attr, index = (
                (match.group(1), int(match.group(2)))
                if match is not None
                else (key.removeprefix("SUMMARY_"), 1)
            )
            for provider in self._config.summary_providers:
                if provider.index == index:
                    return str(getattr(provider, attr.lower(), "") or "")
            return ""
        return self._fixed.get(key, "")

    def check_endpoint_changes(self, changes: dict) -> None:
        """Refuse an endpoint change that would send a stored key somewhere new.

        Raises ValueError when a base URL (or the Google location) changes while
        its provider already holds an API key that is not re-entered in the
        same *changes*, or when a Google location is not a plain region name.
        """
        location = changes.get("GOOGLE_SPEECH_LOCATION")
        if location is not None and str(location).strip():
            if not GOOGLE_LOCATION_RE.match(str(location).strip()):
                raise ValueError(
                    "GOOGLE_SPEECH_LOCATION must be a region name such as eu, us, "
                    "global or europe-west4."
                )
        for key, value in changes.items():
            api_key = endpoint_key_for(key)
            if api_key is None or str(value).strip() == self.current_value(key).strip():
                continue
            if not self.current_value(api_key):
                continue  # nothing stored that could leak
            new_key = str(changes.get(api_key) or "").strip()
            if not new_key or new_key == _MASK:
                raise ValueError(
                    f"Changing {key} requires entering {api_key} again in the same "
                    "save: a stored API key is never sent to a new endpoint."
                )

    def _display_value(self, key: str, raw: str) -> dict:
        """Build one display-field entry, masking secret values."""
        secret = is_secret(key)
        value = ("" if not raw else _MASK) if secret else raw
        return {"key": key, "value": value, "editable": is_editable(key), "secret": secret}

    def display_fields(self) -> list[dict]:
        """Return all keys for display, masking secret values.

        Order: Discord keys, each provider block (by index), then Whisper,
        admin, web and storage keys.
        """
        fields: list[dict] = [
            self._display_value("DISCORD_TOKEN", self._fixed["DISCORD_TOKEN"]),
            self._display_value("DISCORD_GUILD_ID", self._fixed["DISCORD_GUILD_ID"]),
        ]
        for provider in self._config.summary_providers:
            fields.append(
                self._display_value(f"SUMMARY_PROVIDER_{provider.index}", provider.provider)
            )
            fields.append(
                self._display_value(f"SUMMARY_API_KEY_{provider.index}", provider.api_key)
            )
            fields.append(
                self._display_value(f"SUMMARY_MODEL_{provider.index}", provider.model)
            )
            fields.append(
                self._display_value(
                    f"SUMMARY_MEMORY_MODEL_{provider.index}", provider.memory_model
                )
            )
            fields.append(
                self._display_value(f"SUMMARY_BASE_URL_{provider.index}", provider.base_url)
            )
        for key in (
            "TRANSCRIBE_ENGINE",
            "WHISPER_MODEL",
            "WHISPER_LANGUAGE",
            "WHISPER_DEVICE",
            "WHISPER_COMPUTE_TYPE",
            "AUDIO_KEEP",
            "AUDIO_RETENTION_DAYS",
            "VOXTRAL_API_KEY",
            "VOXTRAL_MODEL",
            "VOXTRAL_BASE_URL",
            "ELEVENLABS_API_KEY",
            "ELEVENLABS_MODEL",
            "ELEVENLABS_BASE_URL",
            "GOOGLE_SPEECH_API_KEY",
            "GOOGLE_SPEECH_PROJECT",
            "GOOGLE_SPEECH_LOCATION",
            "GOOGLE_SPEECH_MODEL",
            "GRADIUM_API_KEY",
            "GRADIUM_MODEL",
            "GRADIUM_BASE_URL",
            "TTS_PROVIDER",
            "TTS_MODEL",
            "TTS_VOICE",
            "GRADIUM_TTS_VOICE",
            "ADMIN_USERNAME",
            "ADMIN_PASSWORD",
            "WEB_HOST",
            "WEB_PORT",
            "WEB_SECRET",
            "MCP_ENABLED",
            "MCP_HOST",
            "MCP_PORT",
            "SCRIBER_DATA_DIR",
            "MODEL_PRICING",
            "ALERT_EMAIL_TO",
            "SMTP_HOST",
            "SMTP_PORT",
            "SMTP_SECURITY",
            "SMTP_USERNAME",
            "SMTP_PASSWORD",
            "SMTP_FROM",
        ):
            fields.append(self._display_value(key, self._fixed[key]))
        return fields

    def _persist(self, key: str, value: str) -> None:
        """Write a single key to the .env file, creating the file if missing.

        ``set_key`` writes a temp file and atomically renames it over the
        target. That rename fails with ``EBUSY`` when the .env file is a
        bind-mounted single file (e.g. ``-v ./.env:/app/.env``), because you
        cannot rename over a mount point. Fall back to rewriting the file in
        place, which keeps the mount's inode intact.
        """
        path = pathlib.Path(self.env_file)
        if path.parent != pathlib.Path("."):
            path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        try:
            set_key(str(path), key, value)
        except OSError:
            log.warning(
                "Atomic write to %s failed (bind-mounted file?); "
                "rewriting it in place instead.",
                path,
            )
            self._persist_in_place(path, key, value)

    @staticmethod
    def _persist_in_place(path: pathlib.Path, key: str, value: str) -> None:
        """Update ``key`` in ``path`` without replacing the file's inode.

        Lets ``set_key`` build the new contents in a scratch copy (reusing its
        parsing and quoting), then overwrites the original file's bytes in place
        so a bind-mounted target is updated rather than renamed over.
        """
        with tempfile.TemporaryDirectory() as tmp:
            scratch = pathlib.Path(tmp) / "env"
            shutil.copyfile(path, scratch)
            set_key(str(scratch), key, value)
            shutil.copyfile(scratch, path)


# Module-level singleton shared by all components.
manager: ConfigManager | None = None


def init(env_file: str | None = None) -> ConfigManager:
    """Create the singleton ConfigManager and return it."""
    global manager
    manager = ConfigManager(env_file)
    return manager


def get() -> Config:
    """Return the current configuration snapshot from the singleton manager."""
    if manager is None:
        raise RuntimeError("Configuration is not initialized; call config.init() first.")
    return manager.config
