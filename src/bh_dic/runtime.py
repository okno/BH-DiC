"""Composition root for the single-node BH-DiC runtime."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import shutil

# The only invocation uses a fixed argv, no shell, a timeout, and discarded stderr.
import subprocess  # nosec B404
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bh_dic.ai.planning import PlanningRouter
from bh_dic.application import ApplicationError, ApplicationScope, BHApplicationCoordinator
from bh_dic.approvals.confirmation import ConfirmationHasher
from bh_dic.approvals.models import ActionStatus, PendingAction
from bh_dic.approvals.service import ApprovalService
from bh_dic.approvals.storage import ApprovalRepository, SqlAlchemyApprovalRepository
from bh_dic.audit.service import AuditService
from bh_dic.bridge.client import (
    BridgeEndpoint,
    JsonlBridgeClient,
    build_client_ssl_context,
)
from bh_dic.bridge.planner import BridgePlanningRouter
from bh_dic.bridge.public_hr import BridgePublicHrResponder
from bh_dic.config import AppSettings
from bh_dic.database.engine import Database
from bh_dic.dic.auth import DicAuthOutcomeUnknownError, DicAuthStage, DicSessionManager
from bh_dic.dic.browser import AsyncChromiumSession, BrowserLaunchOptions
from bh_dic.dic.errors import DicConfigurationError, DicSessionVaultError
from bh_dic.dic.mock import MockDicAdapter
from bh_dic.dic.models import DicCredentials, SessionState, SessionStatus
from bh_dic.dic.playwright_adapter import PlaywrightDicAdapter
from bh_dic.dic.protocol import DipendentiInCloudAdapter
from bh_dic.dic.session_vault import FernetSessionVault, resolve_session_vault_path
from bh_dic.discord.approvals import PendingViewRecord, PendingViewSource
from bh_dic.discord.bot import BHDiCBot, StartupStatusSnapshot
from bh_dic.discord.checks import DiscordActor, DiscordGate
from bh_dic.exports import HrExportService
from bh_dic.files.antivirus import ClamAVScanner
from bh_dic.files.mime import ContentMimeDetector
from bh_dic.files.quarantine import QuarantineStore
from bh_dic.files.repository import SqlAlchemyUploadRepository
from bh_dic.files.service import FileService
from bh_dic.model_usage import ModelUsageService, SqlAlchemyModelUsageRepository
from bh_dic.onboarding import LocalTesseractOcr, OnboardingDraftStore
from bh_dic.openai.client import MockPublicHrResponder, PublicHrResponder
from bh_dic.openai.factory import build_intent_client, build_public_hr_responder
from bh_dic.openai.intent_router import IntentRouter, MockIntentRouter, OpenAIIntentRouter
from bh_dic.openai.prompts import build_intent_router_prompt
from bh_dic.policies.engine import PolicyEngine
from bh_dic.policies.feature_flags import DEFAULT_FEATURE_FLAGS, RuntimeFeatureFlags
from bh_dic.policies.roles import LogicalRole
from bh_dic.security.cipher import PayloadCipher
from bh_dic.services.browser_runtime import (
    BrowserCoordinator,
    BrowserOperationQueue,
    ReadRetryPolicy,
)
from bh_dic.services.dic_service import DicService

_MOCK_SECRET = b"BH-DiC synthetic mock key only!!"
logger = logging.getLogger(__name__)
dic_logger = logging.getLogger("bh_dic.browser.runtime")
ModelRouter = IntentRouter | PlanningRouter


def _tesseract_ita_eng_available(executable: str) -> bool:
    """Return a local capability bit without exposing command output or paths."""

    resolved = shutil.which(executable)
    if resolved is None:
        return False
    try:
        completed = subprocess.run(  # noqa: S603  # nosec B603
            [resolved, "--list-langs"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    try:
        languages = set(completed.stdout.decode("utf-8", errors="strict").splitlines())
    except UnicodeDecodeError:
        return False
    return {"ita", "eng"}.issubset(languages)


async def _close_browser_without_masking_primary(
    browser_session: AsyncChromiumSession,
) -> None:
    try:
        await browser_session.close()
    except (asyncio.CancelledError, Exception):
        return


async def _cleanup_failed_runtime_build(
    database: Database,
    *,
    adapter: DipendentiInCloudAdapter | None = None,
    browser_session: AsyncChromiumSession | None = None,
    intent_router: ModelRouter | None = None,
    public_hr_responder: PublicHrResponder | None = None,
) -> None:
    """Release every boundary acquired by a partially constructed runtime."""

    operations: list[Awaitable[None]] = []
    if public_hr_responder is not None:
        operations.append(public_hr_responder.close())
    if intent_router is not None:
        operations.append(intent_router.close())
    if adapter is not None:
        operations.append(adapter.close())
    if browser_session is not None:
        operations.append(browser_session.close())
    operations.append(database.dispose())
    for ordinal, operation in enumerate(operations, start=1):
        try:
            await operation
        except (asyncio.CancelledError, Exception):
            logger.warning(
                "runtime_build_cleanup_failed",
                extra={"boundary_ordinal": ordinal},
            )


class RepositoryPendingViewSource(PendingViewSource):
    def __init__(self, repository: ApprovalRepository) -> None:
        self._repository = repository

    async def pending_views(self) -> tuple[PendingViewRecord, ...]:
        active = {
            ActionStatus.PENDING,
            ActionStatus.PARTIALLY_APPROVED,
            ActionStatus.APPROVED,
        }
        return tuple(
            PendingViewRecord(action.action_id)
            for action in await self._repository.list_actions()
            if action.status in active
        )


@dataclass(slots=True)
class ApplicationRuntime:
    settings: AppSettings
    database: Database
    adapter: DipendentiInCloudAdapter
    coordinator: BHApplicationCoordinator
    bot: BHDiCBot
    approval_repository: ApprovalRepository
    upload_repository: SqlAlchemyUploadRepository
    intent_router: ModelRouter
    browser_session: AsyncChromiumSession | None = None
    session_manager: DicSessionManager | None = None
    public_hr_responder: PublicHrResponder | None = None

    async def close(self) -> None:
        failures: list[BaseException] = []

        async def attempt(operation: Awaitable[None]) -> None:
            try:
                await operation
            except BaseException as exc:
                failures.append(exc)

        try:
            bot_closed = self.bot.is_closed()
        except BaseException as exc:
            failures.append(exc)
            bot_closed = False
        if not bot_closed:
            await attempt(self.bot.close())
        await attempt(self.adapter.close())
        if self.browser_session is not None:
            await attempt(self.browser_session.close())
        if self.public_hr_responder is not None:
            await attempt(self.public_hr_responder.close())
        await attempt(self.intent_router.close())
        await attempt(self.database.dispose())
        if failures:
            raise failures[0]


def _secret_bytes(settings: AppSettings, name: str, value: str | None) -> bytes:
    if value:
        return value.encode("utf-8")
    if settings.mock_mode:
        return hashlib.sha256(_MOCK_SECRET + name.encode("ascii")).digest()
    raise ValueError(f"{name} is required")


def _feature_flags(settings: AppSettings) -> RuntimeFeatureFlags:
    baseline = {name: bool(getattr(settings, name.lower())) for name in DEFAULT_FEATURE_FLAGS}
    return RuntimeFeatureFlags(baseline)


def _configured_id(value: int | None, *, mock_value: int, name: str, mock: bool) -> int:
    if value is not None:
        return value
    if mock:
        return mock_value
    raise ValueError(f"{name} is required")


def _discord_gate(settings: AppSettings) -> DiscordGate:
    guild_id = _configured_id(
        settings.discord_guild_id,
        mock_value=10_000_001,
        name="DISCORD_GUILD_ID",
        mock=settings.mock_mode,
    )
    channel_id = _configured_id(
        settings.discord_channel_id,
        mock_value=10_000_002,
        name="DISCORD_CHANNEL_ID",
        mock=settings.mock_mode,
    )
    return DiscordGate(
        guild_id=guild_id,
        channel_id=channel_id,
        allow_dms=settings.discord_allow_dms,
        dm_allowed_role_ids=settings.discord_dm_allowed_role_ids,
        mention_channel_ids=settings.discord_mention_channel_ids,
        role_mapping={
            LogicalRole.READ_ONLY.value: settings.discord_readonly_role_ids,
            LogicalRole.HR_READ.value: settings.discord_hr_read_role_ids,
            LogicalRole.HR_WRITE.value: settings.discord_hr_write_role_ids,
            LogicalRole.IAM_OPERATOR.value: settings.discord_iam_role_ids,
            LogicalRole.DOCUMENT_OPERATOR.value: settings.discord_document_role_ids,
            LogicalRole.APPROVER.value: settings.discord_approver_role_ids,
            LogicalRole.SECURITY_ADMIN.value: settings.discord_security_admin_role_ids,
            LogicalRole.SYSTEM_ADMIN.value: settings.discord_system_admin_role_ids,
        },
        entitlement_mapping={
            "pii:read": settings.discord_pii_role_ids,
            "payroll:read": settings.discord_payroll_role_ids,
            "documents:metadata": settings.discord_document_metadata_role_ids,
            "protected_documents:download": settings.discord_protected_document_role_ids,
            "balances:read": settings.discord_balance_role_ids,
        },
    )


async def _adapter(
    settings: AppSettings,
    *,
    force_mock_components: bool,
    state_digest_key: bytes,
    authenticate_dic: bool,
) -> tuple[DipendentiInCloudAdapter, AsyncChromiumSession | None, DicSessionManager | None]:
    if settings.mock_mode or force_mock_components:
        mock_adapter = MockDicAdapter(state_digest_key=state_digest_key)
        await mock_adapter.ensure_authenticated()
        return mock_adapter, None, None

    session_path = resolve_session_vault_path(settings.dic_session_state_path, settings.data_dir)
    session_key = settings.dic_session_encryption_key
    if session_key is None:
        raise ValueError("DIC_SESSION_ENCRYPTION_KEY is required")
    session_secret = session_key.get_secret_value()
    vault = FernetSessionVault(session_path, session_secret)
    session_manager = DicSessionManager(vault)
    browser_session = AsyncChromiumSession(
        BrowserLaunchOptions(
            headless=settings.dic_headless,
            locale=settings.dic_locale,
            timezone_id=settings.dic_timezone,
            navigation_timeout_ms=settings.dic_navigation_timeout_seconds * 1_000,
        )
    )
    try:
        try:
            stored_session = session_manager.load_session()
        except DicSessionVaultError:
            if authenticate_dic:
                raise
            dic_logger.warning(
                "dic_session_restore_unavailable",
                extra={"reason": "SESSION_VAULT_INVALID"},
            )
            stored_session = None
        page = await browser_session.start(
            None if stored_session is None else stored_session.storage_state,
            session_storage=(None if stored_session is None else stored_session.session_storage),
        )
        session_persist_lock = asyncio.Lock()

        async def persist_verified_session() -> None:
            persist_failed = False
            try:
                async with session_persist_lock:
                    await session_manager.persist(browser_session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                dic_logger.warning(
                    "dic_session_persist_failed",
                    extra={
                        "reason": "PASSIVE_VERIFIED_SESSION",
                        "exception_type": type(exc).__name__,
                    },
                )
                persist_failed = True
            if persist_failed:
                raise DicSessionVaultError("verified DIC session could not be persisted safely")

        browser_coordinator = BrowserCoordinator(
            queue=BrowserOperationQueue(workers=settings.dic_max_concurrent_browser_operations),
            read_retry=ReadRetryPolicy(
                operation_timeout_seconds=settings.dic_navigation_timeout_seconds
            ),
        )
        live_adapter = PlaywrightDicAdapter(
            page,
            base_url=settings.dic_base_url,
            coordinator=browser_coordinator,
            expected_tenant_id=settings.dic_expected_tenant_id,
            login_timeout_ms=settings.dic_login_timeout_seconds * 1_000,
            quarantine_root=(settings.data_dir / "uploads").resolve(),
            live_writes_enabled=settings.enable_write_actions,
            state_digest_key=state_digest_key,
            verified_session_callback=persist_verified_session,
        )
        if authenticate_dic:
            username = settings.dic_username
            password = settings.dic_password
            if username is None or password is None:
                raise ValueError("DIC credentials are required")
            authenticated = await live_adapter.ensure_authenticated(
                DicCredentials(
                    username=username,
                    password=password,
                    totp=settings.dic_totp_secret,
                )
            )
            if authenticated.state is not SessionState.AUTHENTICATED:
                raise DicAuthOutcomeUnknownError(DicAuthStage.CREDENTIAL_SUBMIT)
            persist_failed = False
            try:
                await session_manager.persist(browser_session)
            except asyncio.CancelledError:
                dic_logger.warning(
                    "dic_session_persist_failed",
                    extra={"reason": "EXPLICIT_AUTH_BUILD_CANCELLED"},
                )
                persist_failed = True
            except Exception as exc:
                dic_logger.warning(
                    "dic_session_persist_failed",
                    extra={
                        "reason": "EXPLICIT_AUTH_BUILD",
                        "exception_type": type(exc).__name__,
                    },
                )
                persist_failed = True
            if persist_failed:
                raise DicAuthOutcomeUnknownError(DicAuthStage.CREDENTIAL_SUBMIT)
        return live_adapter, browser_session, session_manager
    except BaseException:
        await _close_browser_without_masking_primary(browser_session)
        raise


def _bridge_transport(settings: AppSettings) -> JsonlBridgeClient:
    if (
        settings.bridge_ca_path is None
        or settings.bridge_client_cert_path is None
        or settings.bridge_client_key_path is None
    ):
        raise ValueError("planner bridge mTLS configuration is required")
    tls = build_client_ssl_context(
        ca_path=settings.bridge_ca_path,
        client_cert_path=settings.bridge_client_cert_path,
        client_key_path=settings.bridge_client_key_path,
    )
    return JsonlBridgeClient(
        BridgeEndpoint(
            host=settings.bridge_host,
            port=settings.bridge_port,
            server_hostname=settings.bridge_server_name,
            ssl_context=tls,
        )
    )


def _router(settings: AppSettings, *, force_mock_components: bool) -> ModelRouter:
    if settings.mock_mode or force_mock_components:
        return MockIntentRouter(settings.language_profile)
    if settings.model_provider == "bridge":
        return BridgePlanningRouter(
            _bridge_transport(settings),
            timeout_seconds=min(settings.model_timeout_seconds, 60.0),
            configured_model=settings.bridge_model,
        )
    return OpenAIIntentRouter(
        build_intent_client(
            settings,
            developer_prompt=build_intent_router_prompt(settings.language_profile),
        )
    )


async def build_runtime(
    settings: AppSettings,
    *,
    force_mock_components: bool = False,
    authenticate_dic: bool = False,
) -> ApplicationRuntime:
    """Build all boundaries without starting Discord or implicitly submitting DIC credentials.

    ``authenticate_dic`` is reserved for an explicit operator authentication command. The safe
    default only restores the encrypted browser state, so Discord can remain available while an
    expired or missing DIC session is reported as degraded.
    """

    database = Database(settings.database_url)
    database.ensure_sqlite_parent()
    flags = _feature_flags(settings)
    audit_material = _secret_bytes(
        settings,
        "AUDIT_HMAC_KEY",
        settings.audit_hmac_key.get_secret_value() if settings.audit_hmac_key else None,
    )
    encryption_material = _secret_bytes(
        settings,
        "ENCRYPTION_KEY",
        settings.encryption_key.get_secret_value() if settings.encryption_key else None,
    )
    approval_repository = SqlAlchemyApprovalRepository(database.sessions)
    upload_repository = SqlAlchemyUploadRepository(database.sessions)
    model_usage = ModelUsageService(SqlAlchemyModelUsageRepository(database.sessions))
    approval_service = ApprovalService(
        approval_repository,
        ConfirmationHasher(
            hmac.new(audit_material, b"bh-dic:confirmation:v1", hashlib.sha256).digest()
        ),
        writes_enabled=lambda: flags.enabled("ENABLE_WRITE_ACTIONS"),
        default_ttl=timedelta(minutes=settings.pending_action_ttl_minutes),
    )
    capability_set: set[str] = set()
    if settings.clamav_socket:
        capability_set.add("clamav")
    if await asyncio.to_thread(
        _tesseract_ita_eng_available,
        settings.ocr_tesseract_executable,
    ):
        capability_set.add("tesseract_ita_eng")
    capabilities = frozenset(capability_set)
    state_digest_key = hmac.new(audit_material, b"bh-dic:state-digest:v1", hashlib.sha256).digest()
    try:
        adapter, browser_session, session_manager = await _adapter(
            settings,
            force_mock_components=force_mock_components,
            state_digest_key=state_digest_key,
            authenticate_dic=authenticate_dic,
        )
    except BaseException:
        await _cleanup_failed_runtime_build(database)
        raise
    try:
        dic_service = DicService(adapter, flags, capabilities=capabilities)
        file_store = QuarantineStore((settings.data_dir / "uploads").resolve())
        file_service = FileService(
            store=file_store,
            repository=upload_repository,
            mime_detector=ContentMimeDetector(),
            antivirus=ClamAVScanner(settings.clamav_socket),
            max_bytes=settings.upload_max_mb * 1024 * 1024,
            retention=timedelta(hours=settings.upload_retention_hours),
            allowed_mime_types=frozenset(settings.upload_allowed_mime_types),
            clamav_required=settings.clamav_required,
        )
        onboarding_ocr = LocalTesseractOcr(
            quarantine_root=file_store.root,
            executable=settings.ocr_tesseract_executable,
            timeout_seconds=settings.ocr_timeout_seconds,
            max_input_bytes=settings.upload_max_mb * 1024 * 1024,
        )
        gate = _discord_gate(settings)
    except BaseException:
        await _cleanup_failed_runtime_build(
            database,
            adapter=adapter,
            browser_session=browser_session,
        )
        raise
    bot_holder: dict[str, BHDiCBot] = {}

    async def resolve_requester(action: PendingAction) -> DiscordActor:
        bot = bot_holder.get("bot")
        if bot is None:
            raise ApplicationError("Discord requester resolver is unavailable")
        guild = bot.get_guild(int(action.guild_id))
        if guild is None:
            raise ApplicationError("requester guild is unavailable")
        member = guild.get_member(int(action.requester_id))
        if member is None:
            member = await guild.fetch_member(int(action.requester_id))
        return gate.authorize(
            user_id=member.id,
            guild_id=int(action.guild_id),
            channel_id=int(action.channel_id),
            role_ids=[role.id for role in member.roles],
            is_thread=False,
            is_bot=member.bot,
            is_webhook=False,
        )

    configured_model_provider = (
        "mock" if settings.mock_mode or force_mock_components else settings.model_provider
    )
    configured_model_name = (
        "deterministic"
        if settings.mock_mode or force_mock_components
        else (settings.selected_model or "unconfigured")
    )

    dic_reconnect_lock = asyncio.Lock()
    dic_reconnect_outcome_unknown = False

    async def reconnect_dic_session() -> SessionStatus:
        """Perform one credential submit and persist only an attested session."""

        nonlocal dic_reconnect_outcome_unknown
        async with dic_reconnect_lock:
            current_health = await adapter.health()
            if current_health.ready and current_health.authenticated:
                return await adapter.session_status()
            if dic_reconnect_outcome_unknown:
                raise DicAuthOutcomeUnknownError(DicAuthStage.CREDENTIAL_SUBMIT)
            if settings.mock_mode or force_mock_components:
                return await adapter.ensure_authenticated()
            if browser_session is None or session_manager is None:
                raise DicConfigurationError("DIC browser session persistence is unavailable")
            username = settings.dic_username
            password = settings.dic_password
            if username is None or password is None:
                raise DicConfigurationError("DIC credentials are not configured")
            try:
                authenticated = await adapter.ensure_authenticated(
                    DicCredentials(
                        username=username,
                        password=password,
                        totp=settings.dic_totp_secret,
                    )
                )
                if authenticated.state is not SessionState.AUTHENTICATED:
                    raise DicAuthOutcomeUnknownError(DicAuthStage.CREDENTIAL_SUBMIT)
                try:
                    await session_manager.persist(browser_session)
                except asyncio.CancelledError:
                    dic_logger.warning(
                        "dic_session_persist_failed",
                        extra={"reason": "EXPLICIT_AUTH_CANCELLED"},
                    )
                    raise DicAuthOutcomeUnknownError(DicAuthStage.CREDENTIAL_SUBMIT) from None
                except Exception as exc:
                    dic_logger.warning(
                        "dic_session_persist_failed",
                        extra={
                            "reason": "EXPLICIT_AUTH",
                            "exception_type": type(exc).__name__,
                        },
                    )
                    raise DicAuthOutcomeUnknownError(DicAuthStage.CREDENTIAL_SUBMIT) from None
            except DicAuthOutcomeUnknownError:
                dic_reconnect_outcome_unknown = True
                raise
            return authenticated

    try:
        intent_router = _router(settings, force_mock_components=force_mock_components)
    except BaseException:
        await _cleanup_failed_runtime_build(
            database,
            adapter=adapter,
            browser_session=browser_session,
        )
        raise
    try:
        coordinator = BHApplicationCoordinator(
            router=intent_router,
            policy=PolicyEngine(),
            flags=flags,
            dic=dic_service,
            scope=ApplicationScope(
                allowed_guild_ids=frozenset({str(gate.guild_id)}),
                allowed_channel_ids=frozenset(
                    {str(gate.channel_id), *(str(value) for value in gate.mention_channel_ids)}
                ),
                current_tenant_id=settings.dic_expected_tenant_id or "TENANT-SYNTHETIC-MOCK",
                allowed_tenant_ids=frozenset(
                    {settings.dic_expected_tenant_id or "TENANT-SYNTHETIC-MOCK"}
                ),
                capabilities=capabilities,
                mock_mode=settings.mock_mode or force_mock_components,
            ),
            audit=AuditService(database, audit_material),
            approvals=approval_service,
            approval_repository=approval_repository,
            payload_cipher=PayloadCipher(encryption_material),
            files=file_service,
            exports=HrExportService(max_bytes=settings.export_max_mb * 1024 * 1024),
            response_attachment_max_bytes=settings.export_max_mb * 1024 * 1024,
            pseudonym_key=hmac.new(audit_material, b"bh-dic:pseudonym:v1", hashlib.sha256).digest(),
            requester_actor_resolver=(
                None if settings.mock_mode or force_mock_components else resolve_requester
            ),
            language_profile=settings.language_profile,
            today_provider=lambda: datetime.now(ZoneInfo(settings.app_timezone)).date(),
            now_provider=lambda: datetime.now(ZoneInfo(settings.app_timezone)),
            model_usage=model_usage,
            model_provider=configured_model_provider,
            model_name=configured_model_name,
            dic_reconnect_handler=reconnect_dic_session,
            onboarding_ocr=onboarding_ocr,
            onboarding_drafts=OnboardingDraftStore(
                ttl_seconds=min(900, settings.pending_action_ttl_minutes * 60),
            ),
        )
    except BaseException:
        await _cleanup_failed_runtime_build(
            database,
            adapter=adapter,
            browser_session=browser_session,
            intent_router=intent_router,
        )
        raise
    public_hr_responder: PublicHrResponder | None = None
    try:
        application_id = _configured_id(
            settings.discord_application_id,
            mock_value=10_000_003,
            name="DISCORD_APPLICATION_ID",
            mock=settings.mock_mode,
        )
        if settings.discord_interaction_mode == "channel" or settings.discord_allow_dms:
            if settings.mock_mode or force_mock_components:
                public_hr_responder = MockPublicHrResponder()
            elif settings.model_provider == "bridge":
                public_hr_responder = BridgePublicHrResponder(
                    _bridge_transport(settings),
                    timeout_seconds=min(settings.model_timeout_seconds, 60.0),
                    configured_model=settings.bridge_model,
                )
            else:
                public_hr_responder = build_public_hr_responder(settings)

        startup_reconnect_attempted = False

        async def startup_status_probe() -> StartupStatusSnapshot:
            nonlocal startup_reconnect_attempted
            health = await adapter.health()
            if (
                settings.dic_reconnect_on_startup
                and not settings.mock_mode
                and not force_mock_components
                and not (health.ready and health.authenticated)
                and not startup_reconnect_attempted
            ):
                startup_reconnect_attempted = True
                dic_logger.warning("dic_startup_reconnect_started")
                try:
                    await reconnect_dic_session()
                except asyncio.CancelledError:
                    raise
                except DicAuthOutcomeUnknownError as exc:
                    dic_logger.error(
                        "dic_startup_reconnect_outcome_unknown",
                        extra={"stage": exc.stage.value},
                    )
                except Exception as exc:
                    dic_logger.warning(
                        "dic_startup_reconnect_failed",
                        extra={"exception_type": type(exc).__name__},
                    )
                else:
                    dic_logger.info("dic_startup_reconnect_completed")
                health = await adapter.health()
            return StartupStatusSnapshot(
                adapter_ready=health.ready and health.authenticated,
                browser_available=health.browser_available,
                dic_authenticated=health.authenticated,
                write_enabled=flags.enabled("ENABLE_WRITE_ACTIONS"),
                provider=configured_model_provider,
                model=configured_model_name,
            )

        bot = BHDiCBot(
            application_id=application_id,
            guild_id=gate.guild_id,
            gate=gate,
            coordinator=coordinator,
            interaction_mode=settings.discord_interaction_mode,
            publish_sensitive_channel_responses=(
                settings.discord_publish_sensitive_channel_responses
            ),
            upload_max_bytes=settings.upload_max_mb * 1024 * 1024,
            pending_view_source=RepositoryPendingViewSource(approval_repository),
            language_profile=settings.language_profile,
            public_hr_responder=public_hr_responder,
            model_usage=model_usage,
            public_hr_provider=configured_model_provider,
            public_hr_model=configured_model_name,
            startup_status_probe=startup_status_probe,
            sensitive_delivery_mode=settings.discord_sensitive_delivery_mode,
        )
    except BaseException:
        await _cleanup_failed_runtime_build(
            database,
            adapter=adapter,
            browser_session=browser_session,
            intent_router=intent_router,
            public_hr_responder=public_hr_responder,
        )
        raise
    bot_holder["bot"] = bot
    return ApplicationRuntime(
        settings=settings,
        database=database,
        adapter=adapter,
        coordinator=coordinator,
        bot=bot,
        approval_repository=approval_repository,
        upload_repository=upload_repository,
        intent_router=intent_router,
        browser_session=browser_session,
        session_manager=session_manager,
        public_hr_responder=public_hr_responder,
    )
