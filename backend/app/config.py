from functools import lru_cache

from pydantic import BaseModel, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class SourceSite(BaseModel):
    """A subsite of the plan system: its hub page (programme links, update timestamp) and its plan dump."""

    hub_url: str
    plan_url: str


class Settings(BaseSettings):
    """Runtime configuration. Every value can be overridden with a PLANR_* environment variable."""

    model_config = SettingsConfigDict(env_prefix="PLANR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://planr:planr@localhost:5432/planr"
    # Each subsite has its own data and its own update timestamp. Override with a JSON list.
    source_sites: list[SourceSite] = [
        SourceSite(
            hub_url="https://inf.ug.edu.pl/plan/?dialog=grupa",
            plan_url="https://inf.ug.edu.pl/plan/?student=.*&seminarium=.&fakultet=.&format=csv",
        ),
        SourceSite(
            hub_url="https://inf.ug.edu.pl/plan/fiz/",
            plan_url="https://inf.ug.edu.pl/plan/fiz/?student=.*&seminarium=.&fakultet=.&format=csv",
        ),
    ]
    source_timeout_seconds: float = 30.0
    timezone: str = "Europe/Warsaw"
    schema_version: int = 1

    # --- Authentication: Microsoft Entra ID (OpenID Connect, authorization code flow + PKCE) ---
    # Login is enabled only when tenant id, client id, client secret, redirect URI and secret key are set.
    entra_authority: str = "https://login.microsoftonline.com"
    entra_tenant_id: str = ""  # the university tenant (GUID); multi-tenant endpoints are not accepted
    entra_client_id: str = ""
    entra_client_secret: SecretStr = SecretStr("")
    # Browser-facing callback URL registered in Entra, e.g. https://planr.example/api/v1/auth/callback
    auth_redirect_uri: str = ""
    # E-mail domains allowed to log in; subdomains are included (ug.edu.pl also admits studms.ug.edu.pl).
    auth_allowed_email_domains: list[str] = ["ug.edu.pl"]
    auth_timeout_seconds: float = 10.0
    # Signs the short-lived login transaction cookie (state, nonce, PKCE verifier). Use 32+ random bytes.
    secret_key: SecretStr = SecretStr("")
    session_ttl_hours: int = 24 * 14
    session_cookie_name: str = "planr_session"
    # Keep True in production (HTTPS). Set False only for local development over plain HTTP.
    cookie_secure: bool = True
    initial_reputation: int = 10

    @property
    def auth_enabled(self) -> bool:
        return bool(
            self.entra_tenant_id
            and self.entra_client_id
            and self.entra_client_secret.get_secret_value()
            and self.auth_redirect_uri
            and self.secret_key.get_secret_value()
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
