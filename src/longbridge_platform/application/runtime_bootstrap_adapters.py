"""Builder helpers for LongBridge runtime bootstrap assembly."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from typing import Any

from longbridge_platform.application import oauth2_readonly as oauth2_module
from longbridge_platform.application.oauth2_readonly import (
    LongBridgeOAuthError,
    READONLY_ONLY,
    resolve_longbridge_auth_mode,
)


def _build_oauth2_readonly_context(
    env_reader: Callable[..., str | None],
    *,
    pin_snapshot_token: bool = False,
) -> tuple[Any, int]:
    """Hydrate one OAuth token eagerly and return a read-only trade context."""

    config = oauth2_module.LongBridgeOAuthConfig.from_env(env_reader)
    manager = oauth2_module.OAuthTokenManager(
        config, oauth2_module.GcsOAuthTokenStore(config.token_gcs_uri)
    )
    token, generation = manager.get_valid_access_token()
    context = oauth2_module.OAuth2ReadOnlyTradeContext(
        manager,
        base_url=config.base_url,
        pinned_access_token=token if pin_snapshot_token else None,
    )
    return context, generation


@dataclass(frozen=True)
class LongBridgeRuntimeBootstrap:
    project_id: str | None
    secret_name: str
    token_refresh_threshold_days: int
    fetch_token_from_secret_fn: Callable[[str | None, str], str]
    refresh_token_if_needed_fn: Callable[..., str]
    build_contexts_fn: Callable[[str, str, str], tuple[Any, Any]]
    calculate_strategy_indicators_fn: Callable[[Any], Any]
    env_reader: Callable[[str, str], str | None] = os.getenv
    app_key_env_name: str = "LONGPORT_APP_KEY"
    app_secret_env_name: str = "LONGPORT_APP_SECRET"

    def _read_app_credentials(self) -> tuple[str, str]:
        return (
            str(self.env_reader(self.app_key_env_name, "") or ""),
            str(self.env_reader(self.app_secret_env_name, "") or ""),
        )

    def build_contexts(self) -> tuple[Any, Any]:
        """Build broker contexts for a normal runtime bootstrap."""
        if resolve_longbridge_auth_mode(self.env_reader) == "oauth2":
            raise LongBridgeOAuthError(READONLY_ONLY)
        app_key, app_secret = self._read_app_credentials()
        token = self.refresh_token_if_needed_fn(
            self.fetch_token_from_secret_fn(self.project_id, self.secret_name),
            project_id=self.project_id,
            secret_name=self.secret_name,
            app_key=app_key,
            app_secret=app_secret,
            refresh_threshold_days=self.token_refresh_threshold_days,
        )
        return self.build_contexts_fn(app_key, app_secret, token)

    def build_read_only_contexts(self) -> tuple[Any, Any]:
        """Build broker read contexts without refreshing or mutating a token secret."""
        if resolve_longbridge_auth_mode(self.env_reader) == "oauth2":
            context, _generation = _build_oauth2_readonly_context(self.env_reader)
            return None, context
        app_key, app_secret = self._read_app_credentials()
        token = self.fetch_token_from_secret_fn(self.project_id, self.secret_name)
        return self.build_contexts_fn(app_key, app_secret, token)

    def build_account_snapshot_contexts(
        self,
        *,
        fetch_token_with_metadata_fn: Callable[[str | None, str], Any],
    ) -> tuple[Any, Any, str | None]:
        """Build snapshot contexts from one metadata response, without refresh or another read."""
        if resolve_longbridge_auth_mode(self.env_reader) == "oauth2":
            context, generation = _build_oauth2_readonly_context(
                self.env_reader, pin_snapshot_token=True
            )
            return None, context, f"oauth2-gcs-gen:{generation}"
        app_key, app_secret = self._read_app_credentials()
        metadata = fetch_token_with_metadata_fn(self.project_id, self.secret_name)
        token, version_name = _account_snapshot_token_version(metadata)
        quote_context, trade_context = self.build_contexts_fn(app_key, app_secret, token)
        return quote_context, trade_context, version_name

    def __call__(self) -> tuple[Any, Any, Any]:
        quote_context, trade_context = self.build_contexts()
        return self._with_indicators(quote_context, trade_context)

    def validation_cycle(self) -> tuple[Any, Any, Any]:
        """Use the existing token without refreshing it for an observed cycle."""
        quote_context, trade_context = self.build_read_only_contexts()
        return self._with_indicators(quote_context, trade_context)

    def _with_indicators(self, quote_context: Any, trade_context: Any) -> tuple[Any, Any, Any]:
        indicators = self.calculate_strategy_indicators_fn(quote_context)
        if indicators is None:
            raise Exception("Quote data missing or API limited; cannot compute indicators")
        return quote_context, trade_context, indicators


def _account_snapshot_token_version(metadata: Any) -> tuple[str, str | None]:
    """Strip one response value the way token fetch does. Keep that response's version."""
    if isinstance(metadata, str):
        return metadata.strip(), None
    value = getattr(metadata, "value", None)
    version_name = getattr(metadata, "version_name", None)
    if not isinstance(value, str):
        raise RuntimeError("account snapshot token metadata is unavailable")
    token = value.strip()
    if isinstance(version_name, str) and version_name.strip():
        return token, version_name
    return token, None


def build_runtime_bootstrap(
    *,
    project_id: str | None,
    secret_name: str,
    token_refresh_threshold_days: int,
    fetch_token_from_secret_fn: Callable[[str | None, str], str],
    refresh_token_if_needed_fn: Callable[..., str],
    build_contexts_fn: Callable[[str, str, str], tuple[Any, Any]],
    calculate_strategy_indicators_fn: Callable[[Any], Any],
    env_reader: Callable[[str, str], str | None] = os.getenv,
) -> LongBridgeRuntimeBootstrap:
    return LongBridgeRuntimeBootstrap(
        project_id=project_id,
        secret_name=secret_name,
        token_refresh_threshold_days=int(token_refresh_threshold_days),
        fetch_token_from_secret_fn=fetch_token_from_secret_fn,
        refresh_token_if_needed_fn=refresh_token_if_needed_fn,
        build_contexts_fn=build_contexts_fn,
        calculate_strategy_indicators_fn=calculate_strategy_indicators_fn,
        env_reader=env_reader,
    )
