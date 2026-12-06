"""
Configuration settings for Petrosa Trading Engine
"""

from typing import Any, Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings with environment variable support"""

    # Environment
    deployment_tier: Literal["production", "qa"] = Field(
        validation_alias="DEPLOYMENT_TIER"
    )
    environment: str = "development"
    debug: bool = False
    log_level: str = "INFO"
    te_position_persist_failure_threshold: int = Field(
        default=3,
        validation_alias=AliasChoices(
            "TE_POSITION_PERSIST_FAILURE_THRESHOLD",
            "te_position_persist_failure_threshold",
        ),
    )

    # API Configuration
    host: str = "0.0.0.0"
    port: int = 8000
    reload: bool = False

    # Binance API Configuration
    binance_api_key: str | None = None
    binance_api_secret: str | None = None
    binance_testnet: bool = True
    binance_base_url: str = "https://testnet.binance.vision"

    # JWT Configuration
    jwt_secret_key: str | None = None
    jwt_algorithm: str = "HS256"
    jwt_expiration_hours: int = 24

    # Trading Configuration
    simulation_enabled: bool = True
    max_position_size_pct: float = 0.1  # 10%
    max_daily_loss_pct: float = 0.05  # 5%
    max_portfolio_exposure_pct: float = 0.8  # 80%
    risk_management_enabled: bool = True
    te_capital_base: str = Field(
        default="available",
        validation_alias=AliasChoices("TE_CAPITAL_BASE", "te_capital_base"),
    )

    # AC4 of #424 (2026-05-30 OCO incident): minimum stop-loss distance
    # from the live market, in percent. If an adjusted SL would land
    # within this band of market, the PERCENT_PRICE adjuster refuses to
    # return a price — the dispatcher then emits a structured rejection
    # instead of placing a guaranteed-to-trigger stop. Default 6.0%
    # covers typical Binance Futures 4h candle moves (4-5% on alts) plus
    # headroom; can be tightened/relaxed per-deploy via env var.
    te_min_sl_distance_pct: float = 6.0

    # #534 (H6 of #977): WS-driven OCO completion nudge. When enabled, a
    # FILLED ORDER_TRADE_UPDATE on an SL/TP leg that belongs to a tracked OCO
    # pair wakes the _monitor_orders poll immediately instead of waiting for
    # the next 2s cycle. The poll remains the authoritative decision-maker and
    # backstop — WS only shortens detection latency, it never cancels/closes
    # directly, so there is no double-cancel risk. Default off until validated
    # on testnet. Rollback: unset TE_OCO_WS_WAKE_ENABLED (or set false).
    te_oco_ws_wake_enabled: bool = False

    # #651: how protective SL/TP legs are placed. "explicit_qty" (default)
    # sends an explicit quantity equal to the live side position (no
    # closePosition) and runs the leg lifecycle manager (resize on size
    # change, cancel when the side is flat). "close_position" restores the
    # pre-#651 closePosition=true/GTE_GTC legs byte-for-byte (rollback lever).
    # Read through tradeengine.protective_leg_mode.protective_leg_mode().
    te_protective_leg_mode: str = "explicit_qty"
    # #651: periodic full leg-lifecycle sweep interval, in seconds. Event
    # triggers (fills, closes, ACCOUNT_UPDATE) run a side sync immediately;
    # this sweep is the backstop.
    te_protective_leg_sync_interval_sec: float = 30.0
    # #651: a leg younger than this is never cancelled because its side reads
    # flat — Binance positionRisk can lag a fresh entry fill by a few seconds.
    te_protective_leg_flat_grace_sec: float = 30.0
    # #651: in explicit_qty mode, replace legacy closePosition legs on a
    # healthy side with explicit-quantity legs at the same trigger price
    # (new leg placed first; the legacy leg is only cancelled once the
    # replacement is live). Legacy legs keep the residual over-close defect
    # until they are migrated.
    te_protective_leg_migrate_legacy: bool = True

    # Monitoring Configuration
    prometheus_enabled: bool = True
    health_check_interval: int = 30
    te_entry_persist_timeout_seconds: float = 1.0
    # Position store sync (#867). Budget per position call pair; the 2.0 s value is a
    # labelled fallback (the former whole-sync budget) until measured
    # data-manager latency is available from tradeengine_position_sync_duration_seconds.
    te_position_sync_budget_s: float = 2.0
    te_position_sync_concurrency: int = 5
    # An unchanged position is re-sent only after this many seconds (#867).
    # Each record refreshes at 0.5 to 1.0 x this age; at most this many due
    # unchanged records are re-sent per pass, so a restart cannot cause a herd.
    te_position_sync_refresh_s: float = 300.0
    te_position_sync_refresh_max_per_pass: int = 10
    # Longest an entry fill waits for its position identity before it is handled anyway (#737)
    te_entry_link_wait_seconds: float = 10.0

    # Distributed Lock Configuration
    lock_timeout_seconds: int = 60
    heartbeat_interval_seconds: int = 10
    te_lease_safety_margin_s: float = 1.0

    # NATS Configuration
    nats_enabled: bool = False
    nats_url: str | None = None
    nats_servers: str | None = None
    # Align default with shared.constants default and TA bot publisher
    nats_topic_signals: str = "signals.trading.*"
    nats_topic_heartbeat: str = "cio.heartbeat"
    nats_topic_execution_events: str = "execution.events"

    # CIO Enforcement (Ticket #304 / P0 #1)
    enforce_cio_audit: bool = True  # Default to True for maximum safety

    # #599/#790: conservative CIO-aligned fallback when a signal has no leverage.
    # Override explicitly with TE_DEFAULT_LEVERAGE when a deployment requires it.
    te_default_leverage: int = Field(
        default=1,
        validation_alias=AliasChoices("TE_DEFAULT_LEVERAGE", "te_default_leverage"),
    )
    te_hedge_netting_policy: Literal["allow_both", "net", "block_opposite"] = Field(
        default="allow_both",
        validation_alias=AliasChoices(
            "TE_HEDGE_NETTING_POLICY", "te_hedge_netting_policy"
        ),
    )
    te_leverage_cache_ttl_minutes: int = 10
    te_leverage_strict: bool = False

    # API Configuration (for uvicorn)

    api_port: int = 8000

    # Position Reconciliation (FR65)
    position_reconciliation_enabled: bool = True
    position_reconciliation_interval_seconds: int = 60
    # #540: decouple the naked-position watchdog from `simulation_enabled`.
    # The boot gate historically required `not simulation_enabled`, but the
    # live deployment sets TE_NAKED_POSITION_REMEDIATION_MODE while leaving
    # SIMULATION_ENABLED at its True default — so the reconciler/remediator
    # were never constructed and `arm_only` was a silent no-op while real
    # orders filled on Binance (18 naked positions, zero remediation cycles).
    # A naked-position safety net must run whenever real orders can be
    # placed, regardless of the sim flag. Default False = start the watchdog
    # whenever `position_reconciliation_enabled` is True. Set to True to
    # restore the legacy sim-gated behavior (skip when simulation_enabled).
    position_reconciliation_requires_live_only: bool = False

    # AC1 (#459 — 446-C): ExchangeTruthStore read-path feature flag
    # off = legacy paths unchanged; shadow = log divergence only; on = risk reads from exchange
    te_exchange_truth_store_enabled: str = "off"

    # tradeengine#533 (H5 of #977): persist HeartbeatMonitor.restricted_mode
    # across process restarts. "off" keeps the legacy in-memory-only behavior;
    # "on" durably records restricted-mode transitions to MongoDB and restores
    # them at boot (unverifiable state fails closed -> restricted). Default
    # "off" preserves existing behavior until the operator promotes it.
    te_heartbeat_persist_enabled: str = "off"

    # tradeengine#529: backfill exchange-sourced fill audit fields (commission,
    # commissionAsset, realizedPnl) for FILLED Binance USDⓈ-M Futures orders.
    # The synchronous futures_create_order response omits the per-trade fills[]
    # array (unlike Spot), so fee/fee_asset/pnl are unavailable when the
    # execution.events fill event is emitted. When enabled, the exchange makes a
    # best-effort GET /fapi/v1/userTrades (futures_account_trades) call for the
    # filled order and folds the real values into the emitted audit event. The
    # call is best-effort — any failure is swallowed and the order path is never
    # affected. Set TE_FILL_AUDIT_ENRICHMENT_ENABLED=false to disable the extra
    # per-fill REST call per deploy.
    te_fill_audit_enrichment_enabled: bool = True

    te_maker_entry_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "TE_MAKER_ENTRY_ENABLED", "te_maker_entry_enabled"
        ),
    )
    te_maker_entry_timeout_s: float = Field(
        default=5.0,
        validation_alias=AliasChoices(
            "TE_MAKER_ENTRY_TIMEOUT_S", "te_maker_entry_timeout_s"
        ),
    )
    te_maker_entry_fallback: Literal["none", "market"] = Field(
        default="none",
        validation_alias=AliasChoices(
            "TE_MAKER_ENTRY_FALLBACK", "te_maker_entry_fallback"
        ),
    )
    te_cost_filter_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "TE_COST_FILTER_ENABLED", "te_cost_filter_enabled"
        ),
        description="Log per-order cost-to-signal diagnostics without filtering orders.",
    )
    te_risk_fraction: float | None = Field(
        default=None,
        validation_alias=AliasChoices("TE_RISK_FRACTION", "te_risk_fraction"),
        ge=0.0,
        le=1.0,
    )
    te_margin_precheck_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "TE_MARGIN_PRECHECK_ENABLED", "te_margin_precheck_enabled"
        ),
    )
    te_expected_cost_per_unit: float = Field(
        default=0.0,
        validation_alias=AliasChoices(
            "TE_EXPECTED_COST_PER_UNIT", "te_expected_cost_per_unit"
        ),
        ge=0.0,
    )

    # #445: exchange-authoritative naked-position remediation.
    # Modes: "off" (read-only, no writes — detection-only), "dry_run"
    # (log intended actions, no writes), "arm_only" (re-arm protective
    # stops but never flatten), "arm_or_flatten" (full AC2 — re-arm with
    # fallback flatten after grace window).
    # #500: default is "dry_run" (NOT "off"). A fresh deploy that
    # silently ran "off" only incremented the detection counter and took
    # no corrective write action — a "watchdog that never enforces" (see
    # the 2026-07-16 naked-position incident). "dry_run" preserves the
    # no-write safety of "off" for a first boot while making the
    # remediator's intended actions observable in logs, so a missing
    # TE_NAKED_POSITION_REMEDIATION_MODE env can never leave the fleet
    # detection-only-and-blind. Operator promotes dry_run → arm_only →
    # arm_or_flatten after canary validation.
    naked_position_remediation_mode: str = "dry_run"
    # Grace window before fallback flatten kicks in (arm_or_flatten only).
    naked_position_flatten_grace_sec: int = 60
    # Fallback SL/TP distances (% from entry) when local strategy record
    # has no stored stop_loss_price/take_profit_price for a naked position.
    #
    # CRITICAL (2026-07-20 second-wave OCO-orphan incident): the SL fallback
    # MUST clear te_min_sl_distance_pct (the safety floor, default 6.0%).
    # A fallback below the floor is un-armable — the price-adjuster in
    # BinanceFuturesExchange.execute() returns (False, None, reason) for any
    # STOP inside the floor, the re-arm raises, and arm_or_flatten degrades to
    # "flatten everything after the grace window". The old 2.0% value was
    # hardwired to lose that fight. Keep this >= te_min_sl_distance_pct with a
    # small margin so the re-armed stop lands just outside the floor.
    # TP is not floor-constrained (TPs may sit near market), so its fallback
    # is unchanged.
    naked_position_fallback_sl_pct: float = 6.5
    naked_position_fallback_tp_pct: float = 4.0

    # #607: a malformed (inverted-sign) position stuck in arm_only mode used
    # to CRITICAL-log exactly once per detection episode and then go silent
    # for the rest of its lifetime — how BCHUSDT/XRPUSDT floated without TP
    # for 1h15m on 2026-09-20. This bounds how often the remediator re-fires
    # the CRITICAL alert (each time recommending promotion to
    # arm_or_flatten) while the position remains stuck.
    # Copilot review (PR #612): Settings has no env_prefix/alias for the
    # existing "TE_"-documented deployment names, so a plain field default
    # here would silently ignore TE_NAKED_POSITION_MALFORMED_REALERT_INTERVAL_SEC
    # and always fall back to 300s in production. Explicit AliasChoices makes
    # the documented TE_ name actually load, while still accepting the plain
    # field name (e.g. from a .env file or direct kwarg).
    naked_position_malformed_realert_interval_sec: int = Field(
        default=300,
        validation_alias=AliasChoices(
            "TE_NAKED_POSITION_MALFORMED_REALERT_INTERVAL_SEC",
            "naked_position_malformed_realert_interval_sec",
        ),
    )

    # #560: consecutive re-arm failures allowed per (symbol, side) before the
    # remediator backs off instead of retrying every reconciliation cycle
    # (the observed -4130 infinite-retry-loop symptom). Backoff duration in
    # seconds once the threshold is hit.
    naked_position_max_consecutive_arm_failures: int = 5
    naked_position_arm_backoff_cooldown_sec: int = 300

    # #592: ghost-position remediator mode. A `ghost` divergence is a
    # journal-only position (local tracker has it, Binance shows nothing) —
    # this remediator NEVER touches the exchange, it only closes the stale
    # PositionManager.positions entry with an audit record ("void"). This is
    # deliberately the opposite risk profile of naked_position_remediation_mode
    # above (which places/cancels REAL exchange orders): voiding a local-only
    # bookkeeping record has zero exchange-side blast radius, so it defaults
    # to "void" rather than shipping off-by-default. "dry_run" logs the
    # intended void without mutating state; "off" disables remediation
    # entirely (the reconciler still degrades the verdict to `degraded`
    # instead of `unhealthy` for ghost-only divergences either way).
    ghost_position_remediation_mode: str = "void"
    # #739: open position rows above the exchange quantity.
    te_open_row_reconcile_mode: str = "close"
    te_open_row_reconcile_grace_seconds: float = 300.0
    te_open_row_reconcile_confirm_passes: int = 2
    te_open_row_reconcile_max_excess_quantity: float = Field(
        default=0.0,
        validation_alias=AliasChoices(
            "TE_OPEN_ROW_RECONCILE_MAX_EXCESS_QUANTITY",
            "te_open_row_reconcile_max_excess_quantity",
        ),
        ge=0.0,
    )
    te_open_row_reconcile_max_excess_ratio: float = Field(
        default=0.0,
        validation_alias=AliasChoices(
            "TE_OPEN_ROW_RECONCILE_MAX_EXCESS_RATIO",
            "te_open_row_reconcile_max_excess_ratio",
        ),
        ge=0.0,
        le=1.0,
    )

    model_config = {
        "env_file": ".env",
        "case_sensitive": False,
        "extra": "allow",
    }

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

        # Set NATS configuration from constants
        from shared.constants import (
            NATS_ENABLED,
            NATS_TOPIC_EXECUTION_EVENTS,
            NATS_TOPIC_HEARTBEAT,
            NATS_TOPIC_SIGNALS,
            get_nats_connection_string,
        )

        self.nats_enabled = NATS_ENABLED
        if self.nats_enabled:
            self.nats_url = get_nats_connection_string()
            self.nats_servers = self.nats_url
        else:
            self.nats_servers = None

        # Ensure subjects align with shared.constants if env not set
        if not kwargs.get("nats_topic_signals"):
            self.nats_topic_signals = NATS_TOPIC_SIGNALS

        if not kwargs.get("nats_topic_heartbeat"):
            self.nats_topic_heartbeat = NATS_TOPIC_HEARTBEAT

        if not kwargs.get("nats_topic_execution_events"):
            self.nats_topic_execution_events = NATS_TOPIC_EXECUTION_EVENTS

    @property
    def is_production(self) -> bool:
        """Check if running in production environment"""
        return self.environment.lower() == "production"

    @property
    def is_development(self) -> bool:
        """Check if running in development environment"""
        return self.environment.lower() == "development"

    @property
    def is_testing(self) -> bool:
        """Check if running in testing environment"""
        return self.environment.lower() == "testing"

    def validate_required_settings(self) -> None:
        """Validate that required settings are present"""
        if self.is_production:
            if not self.binance_api_key:
                raise ValueError("BINANCE_API_KEY is required in production")
            if not self.binance_api_secret:
                raise ValueError("BINANCE_API_SECRET is required in production")
            if not self.jwt_secret_key:
                raise ValueError("JWT_SECRET_KEY is required in production")


# Global settings instance
settings = Settings()
