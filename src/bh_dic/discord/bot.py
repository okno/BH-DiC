"""Discord bot lifecycle and optional mention/channel modes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from typing import Literal, cast
from uuid import uuid4

import discord
from discord.ext import commands

from bh_dic.dic.errors import DicError, DicUiChangedError
from bh_dic.discord.approvals import PendingViewSource, restore_approval_views
from bh_dic.discord.checks import (
    AccessDenialReason,
    DiscordAccessDenied,
    DiscordActor,
    DiscordGate,
)
from bh_dic.discord.commands import BHCommandGroup
from bh_dic.discord.embeds import result_embed
from bh_dic.discord.interactions import (
    AttachmentPayload,
    InteractionCoordinator,
    InteractionResult,
    ResponseSensitivity,
)
from bh_dic.errors import ApplicationPolicyDenied
from bh_dic.files.mime import canonical_mime
from bh_dic.hr_assistant import (
    HrRequestInputError,
)
from bh_dic.language import BotLanguageProfile
from bh_dic.logging import log_context
from bh_dic.model_usage import (
    ModelUsageKey,
    ModelUsageService,
    ModelUsageStart,
    ModelUsageTotals,
)
from bh_dic.onboarding.intent import is_explicit_employee_onboarding_request
from bh_dic.openai.client import IntentProviderError, PublicHrProviderError, PublicHrResponder
from bh_dic.openai.redaction import UnsafePromptError, prepare_public_hr_input
from bh_dic.security.rate_limit import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

_STARTUP_ONLINE_MESSAGE = "BOT HR Bitcoin Hotel Online!"
_STARTUP_DIC_READY_MESSAGE = "Stato Dipendenti in Cloud: ATTIVO."
_STARTUP_DIC_UNAVAILABLE_MESSAGE = (
    "Stato Dipendenti in Cloud: NON DISPONIBILE. Un amministratore autorizzato può eseguire "
    "`/bh dic reconnect`; nessun tentativo viene ripetuto dopo un esito incerto."
)
_ONBOARDING_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png"})


@dataclass(frozen=True, slots=True)
class StartupStatusSnapshot:
    adapter_ready: bool
    browser_available: bool
    dic_authenticated: bool
    write_enabled: bool
    provider: str
    model: str


class BHDiCBot(commands.Bot):
    def __init__(
        self,
        *,
        application_id: int,
        guild_id: int,
        gate: DiscordGate,
        coordinator: InteractionCoordinator,
        interaction_mode: Literal["slash", "mention", "channel"] = "slash",
        publish_sensitive_channel_responses: bool = False,
        upload_max_bytes: int = 20 * 1024 * 1024,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        message_rate_limiter: SlidingWindowRateLimiter | None = None,
        global_message_rate_limiter: SlidingWindowRateLimiter | None = None,
        pending_view_source: PendingViewSource | None = None,
        language_profile: BotLanguageProfile | None = None,
        public_hr_responder: PublicHrResponder | None = None,
        model_usage: ModelUsageService | None = None,
        public_hr_provider: str = "unconfigured",
        public_hr_model: str = "unconfigured",
        startup_status_probe: Callable[[], Awaitable[StartupStatusSnapshot | bool]] | None = None,
        sensitive_delivery_mode: Literal["ephemeral_only", "dm_or_ephemeral"] = "ephemeral_only",
    ) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        if interaction_mode in {"mention", "channel"}:
            intents.guild_messages = True
            intents.message_content = True
        if gate.allow_dms:
            intents.dm_messages = True
            intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned, intents=intents, application_id=application_id
        )
        self.allowed_guild = discord.Object(id=guild_id)
        self.gate = gate
        self.coordinator = coordinator
        self.interaction_mode = interaction_mode
        self.publish_sensitive_channel_responses = publish_sensitive_channel_responses
        self.pending_view_source = pending_view_source
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(limit=30, window_seconds=60)
        self.message_rate_limiter = message_rate_limiter or SlidingWindowRateLimiter(
            limit=10, window_seconds=60
        )
        self.global_message_rate_limiter = global_message_rate_limiter or SlidingWindowRateLimiter(
            limit=60, window_seconds=60
        )
        self._public_hr_slots = asyncio.Semaphore(4)
        self.bh_commands = BHCommandGroup(
            gate=gate,
            coordinator=coordinator,
            upload_max_bytes=upload_max_bytes,
            publish_sensitive_channel_responses=publish_sensitive_channel_responses,
            rate_limiter=self.rate_limiter,
            language_profile=language_profile,
        )
        self._upload_max_bytes = upload_max_bytes
        self.language_profile = language_profile
        if (interaction_mode == "channel" or gate.allow_dms) and public_hr_responder is None:
            raise ValueError("conversational message mode requires a public HR responder")
        self.public_hr_responder = public_hr_responder
        self.model_usage = model_usage
        self.public_hr_provider = public_hr_provider
        self.public_hr_model = public_hr_model
        self.startup_status_probe = startup_status_probe
        self.sensitive_delivery_mode = sensitive_delivery_mode
        self._startup_notice_sent = False
        self._startup_notice_lock = asyncio.Lock()

    async def setup_hook(self) -> None:
        self.tree.add_command(self.bh_commands, guild=self.allowed_guild)
        if self.pending_view_source is not None:
            restored = await restore_approval_views(
                self, self.bh_commands, self.pending_view_source
            )
            logger.info("discord_approval_views_restored", extra={"count": restored})

    async def on_ready(self) -> None:
        logger.info("discord_ready", extra={"guild_id": self.allowed_guild.id})
        await self._send_startup_notice()

    async def _send_startup_notice(self) -> None:
        """Publish one non-sensitive availability notice for each bot process start."""

        async with self._startup_notice_lock:
            if self._startup_notice_sent:
                return
            channel = self.get_channel(self.gate.channel_id)
            if channel is None or not hasattr(channel, "send"):
                logger.warning("discord_startup_notice_channel_unavailable")
                return
            message_channel = cast(discord.abc.Messageable, channel)
            snapshot = StartupStatusSnapshot(
                adapter_ready=False,
                browser_available=False,
                dic_authenticated=False,
                write_enabled=False,
                provider=self.public_hr_provider,
                model=self.public_hr_model,
            )
            if self.startup_status_probe is not None:
                try:
                    probed = await self.startup_status_probe()
                    if isinstance(probed, StartupStatusSnapshot):
                        snapshot = probed
                    else:
                        snapshot = StartupStatusSnapshot(
                            adapter_ready=probed,
                            browser_available=probed,
                            dic_authenticated=probed,
                            write_enabled=False,
                            provider=self.public_hr_provider,
                            model=self.public_hr_model,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "discord_startup_status_probe_failed",
                        extra={"exception_type": type(exc).__name__},
                    )
            status = (
                _STARTUP_DIC_READY_MESSAGE
                if snapshot.adapter_ready and snapshot.dic_authenticated
                else _STARTUP_DIC_UNAVAILABLE_MESSAGE
            )
            status_lines = (
                f"Adapter: {'READY' if snapshot.adapter_ready else 'DEGRADED'}",
                f"Browser: {'available' if snapshot.browser_available else 'unavailable'}",
                f"DIC tenant: {'AUTHENTICATED' if snapshot.dic_authenticated else 'UNAVAILABLE'}",
                f"Write kill switch: {'ENABLED' if snapshot.write_enabled else 'DISABLED'}",
                f"Provider/modello AI: {snapshot.provider} · {snapshot.model}",
            )
            try:
                await message_channel.send(
                    "\n".join((_STARTUP_ONLINE_MESSAGE, status, *status_lines)),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "discord_startup_notice_failed",
                    extra={"exception_type": type(exc).__name__},
                )
                return
            self._startup_notice_sent = True
            logger.info(
                "discord_startup_notice_sent",
                extra={
                    "dic_available": snapshot.adapter_ready and snapshot.dic_authenticated,
                },
            )

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.webhook_id is not None:
            return
        if message.guild is None:
            if not self.gate.allow_dms:
                return
            correlation_id = f"dm-{uuid4().hex}"
            with log_context(correlation_id=correlation_id, guild_id=self.gate.guild_id):
                await self._dispatch_dm_message(message, correlation_id)
            return
        if self.interaction_mode == "slash":
            return
        if isinstance(message.channel, discord.Thread):
            return
        is_mentioned = self.user is not None and self.user in message.mentions
        referenced = getattr(getattr(message, "reference", None), "resolved", None)
        is_reply_to_bot = (
            self.user is not None
            and isinstance(referenced, discord.Message)
            and referenced.author.id == self.user.id
        )
        if self.interaction_mode == "mention" and not is_mentioned and not is_reply_to_bot:
            return
        if self.interaction_mode == "channel" and message.channel.id != self.gate.channel_id:
            return
        request = message.content
        if is_mentioned and self.user is not None:
            request = request.replace(self.user.mention, "", 1).strip()
        correlation_id = f"msg-{uuid4().hex}"
        with log_context(
            correlation_id=correlation_id,
            guild_id=message.guild.id,
            channel_id=message.channel.id,
        ):
            await self._dispatch_message(message, request, correlation_id)

    async def _dispatch_dm_message(
        self,
        message: discord.Message,
        correlation_id: str,
    ) -> None:
        try:
            guild = self.get_guild(self.gate.guild_id)
            if guild is None:
                raise DiscordAccessDenied(AccessDenialReason.GUILD_NOT_ALLOWED)
            # Always refresh the member and its current roles; a cached member is not
            # sufficient for private access to HR data.
            member = await guild.fetch_member(message.author.id)
            actor = self.gate.authorize_dm(
                user_id=member.id,
                verified_guild_id=guild.id,
                role_ids=[role.id for role in member.roles],
                is_bot=member.bot,
            )
            await self._dispatch_message(
                message,
                message.content,
                correlation_id,
                actor=actor,
                private_transport=True,
            )
        except DiscordAccessDenied as exc:
            logger.warning(
                "discord_dm_access_denied",
                extra={"reason": exc.reason.value},
            )
            await message.reply(
                "Messaggio privato non autorizzato.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "discord_dm_member_verification_failed",
                extra={"exception_type": type(exc).__name__},
            )
            await message.reply(
                "Non posso verificare in modo sicuro la tua appartenenza e i ruoli correnti.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _dispatch_message(
        self,
        message: discord.Message,
        request: str,
        correlation_id: str,
        *,
        actor: DiscordActor | None = None,
        private_transport: bool = False,
    ) -> None:
        try:
            if actor is None:
                guild = message.guild
                if guild is None:
                    raise DiscordAccessDenied(AccessDenialReason.DM_NOT_ALLOWED)
                actor = self.gate.authorize(
                    user_id=message.author.id,
                    guild_id=guild.id,
                    channel_id=message.channel.id,
                    role_ids=[role.id for role in getattr(message.author, "roles", [])],
                    is_thread=False,
                    is_bot=message.author.bot,
                    is_webhook=message.webhook_id is not None,
                    allow_mention_channel=self.interaction_mode == "mention",
                )
            if not isinstance(actor, DiscordActor):
                raise TypeError("message actor is invalid")
            limiter = (
                self.message_rate_limiter
                if self.interaction_mode == "channel"
                else self.rate_limiter
            )
            rate_limit = await limiter.check(str(actor.user_id))
            if rate_limit.allowed and self.interaction_mode == "channel" and not private_transport:
                rate_limit = await self.global_message_rate_limiter.check(
                    f"{actor.guild_id}:{actor.channel_id}"
                )
            if not rate_limit.allowed:
                await message.reply(
                    "Troppe richieste. Riprova tra pochi secondi.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            if getattr(message, "attachments", ()):
                await self._dispatch_message_attachments(
                    message,
                    request,
                    actor,
                    private_transport=private_transport,
                )
                return
            if self.interaction_mode == "channel" or private_transport:
                result = await self.coordinator.ask(actor, request)
                if result.public_hr_fallback:
                    if self._public_hr_slots.locked():
                        await message.reply(
                            "L'assistente HR sta gestendo altre richieste. "
                            "Riprova tra pochi secondi.",
                            mention_author=False,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        return
                    async with self._public_hr_slots:
                        await self._reply_as_public_hr(
                            message,
                            request,
                            result.correlation_id or correlation_id,
                        )
                    return
                await self._reply_with_result(
                    message,
                    result,
                    private_transport=private_transport,
                )
                return
            result = await self.coordinator.ask(actor, request)
            if result.ephemeral:
                await message.reply(
                    "Per questa risposta sensibile usa `/bh ask`; "
                    "la modalità messaggio non è ephemeral.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            await message.reply(
                embed=result_embed(result, self.language_profile),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except DiscordAccessDenied as exc:
            logger.warning(
                "discord_message_access_denied",
                extra={"reason": exc.reason.value},
            )
            try:
                await message.reply(
                    "Richiesta non autorizzata per questo server, canale o ruolo.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return

        except ApplicationPolicyDenied as exc:
            logger.info(
                "discord_message_policy_denied",
                extra={"reason": exc.decision.code.value},
            )
            if exc.decision.code.value == "FEATURE_DISABLED":
                reply = "Funzione disabilitata dalla policy operativa corrente."
            elif exc.decision.code.value == "ROLE_DENIED":
                reply = "Il tuo ruolo Discord non autorizza questa funzione."
            else:
                reply = "La policy applicativa non autorizza questa richiesta."
            if exc.correlation_id:
                reply += f" Correlation ID: `{exc.correlation_id}`."
            try:
                await message.reply(
                    reply,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return
        except (HrRequestInputError, UnsafePromptError):
            logger.info("discord_message_hr_request_rejected_locally")
            try:
                await message.reply(
                    "Richiesta rifiutata localmente: usa un solo ID o nome dipendente e non "
                    "includere istruzioni tecniche o di bypass.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return
        except IntentProviderError as exc:
            logger.warning(
                "discord_message_intent_provider_unavailable",
                extra={"exception_type": type(exc).__name__},
            )
            try:
                await message.reply(
                    "Il servizio AI non ha completato il routing. Nessuna operazione DIC è "
                    "stata eseguita; riprova più tardi.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return
        except DicUiChangedError as exc:
            logger.warning(
                "discord_message_dic_ui_contract_changed",
                extra={"exception_type": type(exc).__name__},
            )
            try:
                await message.reply(
                    "La sessione DIC è attiva, ma la pagina richiesta è cambiata. Nessun dato "
                    "è stato modificato; segnala la richiesta all'amministratore del bot.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return
        except (DicError, TimeoutError) as exc:
            logger.warning(
                "discord_message_dic_unavailable",
                extra={"exception_type": type(exc).__name__},
            )
            try:
                await message.reply(
                    "Dipendenti in Cloud non è disponibile o la sessione verificata è scaduta. "
                    "Nessuna operazione è stata completata.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return
        except Exception as exc:
            logger.error(
                "discord_message_failed",
                extra={"error_code": "UNEXPECTED_ERROR", "exception_type": type(exc).__name__},
            )
            try:
                await message.reply(
                    "Operazione non completata. Riprova; per un caso individuale usa `/bh ask` "
                    "solo se sei autorizzato, altrimenti contatta HR.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                return

    async def _dispatch_message_attachments(
        self,
        message: discord.Message,
        request: str,
        actor: DiscordActor,
        *,
        private_transport: bool,
    ) -> None:
        """Route explicit image onboarding requests without exposing bytes to a model."""

        attachments = tuple(message.attachments)
        if not is_explicit_employee_onboarding_request(request):
            await self._reply_with_result(
                message,
                self._onboarding_transport_result(
                    "Allegati non elaborati",
                    "Per avviare la bozza scrivi chiaramente `Aggiungi nuovo dipendente` "
                    "insieme a uno-quattro documenti JPEG o PNG.",
                ),
                private_transport=private_transport,
            )
            return
        if not 1 <= len(attachments) <= 4:
            await self._reply_with_result(
                message,
                self._onboarding_transport_result(
                    "Numero di documenti non valido",
                    "Invia da uno a quattro documenti JPEG o PNG per ogni bozza.",
                ),
                private_transport=private_transport,
            )
            return

        declared_sizes: list[int] = []
        for attachment in attachments:
            size = attachment.size
            if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                await self._reply_with_result(
                    message,
                    self._onboarding_transport_result(
                        "Documento non valido",
                        "La dimensione dichiarata di un documento non è valida.",
                    ),
                    private_transport=private_transport,
                )
                return
            declared_sizes.append(size)
        if any(size > self._upload_max_bytes for size in declared_sizes):
            await self._reply_with_result(
                message,
                self._onboarding_transport_result(
                    "Allegato troppo grande",
                    "Un documento supera il limite di upload configurato.",
                ),
                private_transport=private_transport,
            )
            return
        if sum(declared_sizes) > self._upload_max_bytes:
            await self._reply_with_result(
                message,
                self._onboarding_transport_result(
                    "Allegati troppo grandi",
                    "La dimensione cumulativa supera il limite di upload configurato.",
                ),
                private_transport=private_transport,
            )
            return
        if any(
            canonical_mime(attachment.content_type) not in _ONBOARDING_IMAGE_MIME_TYPES
            for attachment in attachments
        ):
            await self._reply_with_result(
                message,
                self._onboarding_transport_result(
                    "Formato documento non supportato",
                    "Per la bozza onboarding sono accettati esclusivamente JPEG e PNG.",
                ),
                private_transport=private_transport,
            )
            return

        payloads: list[AttachmentPayload] = []
        for attachment, declared_size in zip(attachments, declared_sizes, strict=True):
            content = await attachment.read(use_cached=True)
            if len(content) != declared_size or len(content) > self._upload_max_bytes:
                await self._reply_with_result(
                    message,
                    self._onboarding_transport_result(
                        "Documento non valido",
                        "La dimensione ricevuta non coincide con quella dichiarata.",
                    ),
                    private_transport=private_transport,
                )
                return
            payloads.append(
                AttachmentPayload(
                    original_filename=attachment.filename,
                    content_type=canonical_mime(attachment.content_type),
                    declared_size=declared_size,
                    content=content,
                )
            )

        result = await self.coordinator.onboard_documents(actor, tuple(payloads))
        await self._reply_with_result(
            message,
            result,
            private_transport=private_transport,
        )

    @staticmethod
    def _onboarding_transport_result(title: str, description: str) -> InteractionResult:
        return InteractionResult(
            title=title,
            description=description,
            sensitivity=ResponseSensitivity.PUBLIC_AGGREGATE,
            success=False,
        )

    async def _reply_with_result(
        self,
        message: discord.Message,
        result: object,
        *,
        private_transport: bool = False,
    ) -> None:
        if not isinstance(result, InteractionResult):
            raise TypeError("coordinator returned an invalid interaction result")
        if (
            result.ephemeral
            and not private_transport
            and not self.publish_sensitive_channel_responses
        ):
            if self.sensitive_delivery_mode == "dm_or_ephemeral" and hasattr(
                message.author, "send"
            ):
                try:
                    files = [
                        discord.File(BytesIO(item.content), filename=item.filename)
                        for item in result.attachments
                    ]
                    await message.author.send(
                        embed=result_embed(result, self.language_profile),
                        files=files,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    await message.reply(
                        "Ti ho inviato il risultato HR sensibile in privato.",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                except (discord.Forbidden, discord.HTTPException):
                    pass
            await message.reply(
                "La risposta contiene dati HR sensibili. Usa `/bh ask` oppure abilita "
                "esplicitamente la pubblicazione nel canale HR protetto.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        view = self.bh_commands.result_view(
            result,
            requester_user_id=message.author.id,
        )
        files = [
            discord.File(BytesIO(attachment.content), filename=attachment.filename)
            for attachment in result.attachments
        ]
        await message.reply(
            embed=result_embed(result, self.language_profile),
            view=cast(discord.ui.View, view),
            files=files,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        for index, chunk in enumerate(result.messages, start=1):
            await message.channel.send(
                f"Parte {index}/{len(result.messages)}\n{chunk}",
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _reply_as_public_hr(
        self,
        message: discord.Message,
        request: str,
        correlation_id: str,
    ) -> None:
        responder = self.public_hr_responder
        if responder is None:
            raise RuntimeError("public HR responder is unavailable")
        try:
            prepare_public_hr_input(request)
        except (UnsafePromptError, ValueError):
            logger.info("public_hr_request_rejected_locally")
            await message.reply(
                "Formula una domanda HR generale senza dati personali, segreti o istruzioni "
                "tecniche. Per casi individuali usa `/bh ask` solo se sei autorizzato; "
                "altrimenti contatta HR.\n\n"
                "**Token AI — questa richiesta:** nessuna chiamata AI · input 0 · output 0 · "
                "totale 0",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        usage_key = ModelUsageKey(
            correlation_id=correlation_id,
            purpose="public_hr_response",
            ordinal=1,
        )
        usage_started = False
        if self.model_usage is not None:
            await self.model_usage.start(
                ModelUsageStart(
                    key=usage_key,
                    provider=self.public_hr_provider,
                    model=self.public_hr_model,
                )
            )
            usage_started = True
        try:
            response = await responder.respond(request)
        except asyncio.CancelledError:
            if usage_started and self.model_usage is not None:
                try:
                    await asyncio.shield(
                        self.model_usage.complete(
                            usage_key,
                            response_received=False,
                            usage=None,
                        )
                    )
                except (asyncio.CancelledError, Exception):
                    # Usage telemetry must never replace the cancellation that initiated
                    # shutdown. The STARTED row remains an explicit, auditable gap.
                    logger.warning("public_hr_usage_completion_failed_during_cancellation")
            raise
        except PublicHrProviderError as exc:
            if usage_started and self.model_usage is not None:
                await self.model_usage.complete(
                    usage_key,
                    response_received=exc.response_received,
                    usage=exc.usage,
                )
            logger.warning(
                "public_hr_provider_unavailable",
                extra={
                    "provider": exc.provider,
                    "model": exc.model,
                    "response_received": exc.response_received,
                },
            )
            await message.reply(
                self._offline_public_hr_reply(request)
                + f"{await self._public_hr_usage_footer(correlation_id)}",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception:
            if usage_started and self.model_usage is not None:
                await self.model_usage.complete(
                    usage_key,
                    response_received=False,
                    usage=None,
                )
            raise
        if usage_started and self.model_usage is not None:
            await self.model_usage.complete(
                usage_key,
                response_received=True,
                usage=response.usage,
            )
        logger.info(
            "public_hr_response_completed",
            extra={
                "provider": response.provider,
                "model": response.model,
                "usage_reported": response.usage is not None,
            },
        )
        await message.reply(
            f"{response.text}{await self._public_hr_usage_footer(correlation_id)}",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _offline_public_hr_reply(request: str) -> str:
        """Keep channel conversation useful when the optional planner bridge is down."""

        lowered = request.casefold()
        if any(term in lowered for term in ("ferie", "permesso", "assenza", "malattia")):
            topic = "ferie, permessi e assenze"
        elif any(term in lowered for term in ("busta", "cedolino", "stipend", "retribuz", "netto")):
            topic = "buste paga e retribuzioni"
        elif any(term in lowered for term in ("contratt", "scadenza", "ccnl")):
            topic = "contratti e scadenze"
        elif any(
            term in lowered for term in ("dipendent", "collaborator", "organico", "personale")
        ):
            topic = "anagrafica e organico"
        else:
            topic = "gestione HR"
        return (
            f"Ti seguo: stai parlando di {topic}. In questo momento il planner AI remoto "
            "non risponde e l'assistente conversazionale non è disponibile, ma il bot "
            "resta operativo sulle rotte DiC locali. "
            "Per un dato del sito scrivi la persona, il periodo o l'operazione da eseguire "
            "e la verifico senza inventare valori."
        )

    async def _public_hr_usage_footer(self, correlation_id: str) -> str:
        if self.model_usage is None:
            return ""
        current = await self.model_usage.totals(correlation_id=correlation_id)
        cumulative = await self.model_usage.totals()
        return (
            f"\n\n**Token AI — questa richiesta:** {self._format_request_usage(current)}\n"
            f"**Token AI — cumulativo locale:** {self._format_cumulative_usage(cumulative)}"
        )

    @staticmethod
    def _format_request_usage(totals: ModelUsageTotals) -> str:
        if totals.reported_calls:
            usage = totals.usage
            rendered = (
                f"input {usage.input_tokens} · output {usage.output_tokens} · "
                f"totale {usage.total_tokens}"
            )
            gaps = totals.started_calls + totals.unavailable_calls + totals.unknown_calls
            if gaps:
                rendered += f" · contatori mancanti/incerti {gaps}"
            return rendered
        if totals.unavailable_calls:
            return "risposta ricevuta, ma il provider non ha restituito i contatori"
        if totals.unknown_calls or totals.started_calls:
            return "esito remoto non determinabile; nessuna stima inventata"
        return "nessuna chiamata AI · input 0 · output 0 · totale 0"

    @staticmethod
    def _format_cumulative_usage(totals: ModelUsageTotals) -> str:
        if totals.total_calls == 0:
            return "nessuna chiamata registrata"
        since = (
            totals.first_recorded_at.date().isoformat()
            if totals.first_recorded_at is not None
            else "data non disponibile"
        )
        usage = totals.usage
        gaps = totals.started_calls + totals.unavailable_calls + totals.unknown_calls
        return (
            f"dal {since}: {totals.total_calls} chiamate · input {usage.input_tokens} · "
            f"output {usage.output_tokens} · totale {usage.total_tokens} · "
            f"contatori mancanti/incerti {gaps}"
        )

    async def close(self) -> None:
        await super().close()
