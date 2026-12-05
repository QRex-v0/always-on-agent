"""Settings for the web server, taken from agent.config so tests can build their own."""

from dataclasses import dataclass, field

from agent import config


@dataclass(frozen=True)
class WebSettings:
    public_hostname: str | None
    team_domain: str | None
    aud: str | None
    allowed_emails: frozenset[str]
    # Set only by `agent web --dev-user` / `agent dev`; never read from the environment.
    dev_user: str | None = None
    rate_per_minute: int = 5
    rate_per_hour: int = 60
    max_message_chars: int = 8000
    max_conversations_per_user: int = 50
    sandbox_label: str = "Docker · no network"
    brand: str = "Oriens Labs"
    product_name: str = "Always-on Agent"
    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, dev_user: str | None = None) -> "WebSettings":
        network = config.SANDBOX_NETWORK
        return cls(
            public_hostname=config.PUBLIC_HOSTNAME,
            team_domain=config.CF_ACCESS_TEAM_DOMAIN,
            aud=config.CF_ACCESS_AUD,
            allowed_emails=frozenset(config.ALLOWED_EMAILS),
            dev_user=dev_user.strip().lower() if dev_user else None,
            rate_per_minute=config.RATE_LIMIT_PER_MINUTE,
            rate_per_hour=config.RATE_LIMIT_PER_HOUR,
            max_message_chars=config.MAX_MESSAGE_CHARS,
            max_conversations_per_user=config.MAX_CONVERSATIONS_PER_USER,
            sandbox_label="Docker · no network" if network == "none" else f"Docker · network: {network}",
        )

    @property
    def dev_mode(self) -> bool:
        return self.dev_user is not None

    def missing(self) -> list[str]:
        """Settings production sign-in needs that are not set."""
        if self.dev_mode:
            return []
        names = {
            "PUBLIC_HOSTNAME": self.public_hostname,
            "CF_ACCESS_TEAM_DOMAIN": self.team_domain,
            "CF_ACCESS_AUD": self.aud,
            "ALLOWED_EMAILS": self.allowed_emails,
        }
        return [name for name, value in names.items() if not value]
