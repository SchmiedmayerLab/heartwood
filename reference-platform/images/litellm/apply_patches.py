# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Apply the platform's accounting and model-connection changes to the pinned proxy image."""

import sysconfig
from pathlib import Path
from shutil import copyfile

_STARTUP = """
    if prisma_client is not None:
        startup_prisma: Final = prisma_client
"""
_ROUTERS = """
app.include_router(router)
app.include_router(response_router)
"""
_ACCOUNTING_FIELDS = (
    '\n_ACCOUNTING_ONLY_FIELDS: Final = frozenset({"accounting_payload", '
    '"accounting_log_disabled", "accounting_delivery_id"})\n'
)
_INSERTED_DELIVERIES = """
        accepted_ids: Final = frozenset(str(row["delivery_id"]) for row in inserted_deliveries)
"""
_APPLIED_DELIVERIES = (
    "\n                    await transaction.execute_raw("
    "_APPLIED, tuple(row.delivery_id for row in claimed))\n"
)
_CALL_ID = """
        litellm_call_id: Final = resolve_litellm_call_id(request.headers.get("x-litellm-call-id"))
        self.data["litellm_call_id"] = litellm_call_id
"""
_UPDATE_SPEND = """
        use_ledger: Final = proxy_settings.get("use_spend_logs_ledger", True) is not False
        request_fields: Final = _SPEND_METADATA_ADAPTER.validate_python(kwargs or {})
"""
_RECORD_SPEND = """
            if not await self._record_spend_log(
                payload=payload,
                prisma_client=prisma_client,
                disable_spend_logs=not keep_spend_logs,
                llm_router=llm_router,
            ):
                return False
"""
_LOGGING_OBJECT = """
        self.data["litellm_logging_obj"] = logging_obj

        # Merge model-level guardrails before pre_call_hook so DB/UI-configured
"""
_STREAM_SUCCESS = """
                asyncio.create_task(
                    self.logging_obj.dispatch_success_handlers(
"""
_CALLBACK_DETAILS = """
                    if isinstance(callback, ShadowEvalLogger) and (
"""


def replace_once(source: str, anchor: str, replacement: str) -> str:
    """Refuse a base image whose source no longer matches the patch."""
    if source.count(anchor) != 1:
        raise ValueError(f"Expected one instance of the proxy source anchor {anchor.strip()!r}")
    return source.replace(anchor, replacement, 1)


def write_source(path: Path, source: str) -> None:
    """Compile an edited source file before installing it."""
    compile(source, str(path), "exec")
    path.write_text(source, encoding="utf-8")


def patch_ledger(repositories: Path) -> None:
    """Attach receipt changes to the proxy's existing ledger transactions."""
    spend_logs = repositories / "table_repositories.py"
    source = replace_once(
        spend_logs.read_text(encoding="utf-8"),
        _ACCOUNTING_FIELDS,
        """
_ACCOUNTING_ONLY_FIELDS: Final = frozenset({
    "accounting_payload", "accounting_log_disabled", "accounting_delivery_id",
    "heartwood_request_id", "heartwood_worker_token",
})
""",
    )
    source = replace_once(
        source,
        _INSERTED_DELIVERIES,
        _INSERTED_DELIVERIES
        + """
        from litellm.proxy.heartwood_request_accounting import expect_delivery

        for row in rows:
            request_id = row.get("heartwood_request_id")
            if isinstance(request_id, str) and _delivery_id(row) in accepted_ids:
                token = row.get("heartwood_worker_token")
                if not isinstance(token, str) or _settles_once(row):
                    raise ValueError("Invalid worker accounting delivery")
                await expect_delivery(
                    transaction, request_id, token, _delivery_id(row), row.get("spend")
                )
""",
    )
    write_source(spend_logs, source)
    delivery = repositories / "accounting_delivery_repository.py"
    source = replace_once(
        delivery.read_text(encoding="utf-8"),
        _APPLIED_DELIVERIES,
        _APPLIED_DELIVERIES
        + """                    from litellm.proxy.heartwood_request_accounting import mark_applied

                    await mark_applied(transaction, tuple(row.delivery_id for row in claimed))
""",
    )
    write_source(delivery, source)


def patch_worker_calls(proxy: Path) -> None:
    """Record authenticated chat calls and persist their spend delivery directly."""
    processing = proxy / "common_request_processing.py"
    source = replace_once(
        processing.read_text(encoding="utf-8"),
        "    def __init__(self, data: dict, served_model: str | None = None):\n"
        "        self.data = data\n",
        """    def __init__(self, data: dict, served_model: str | None = None):
        self.data = data
        # The fields the client sent, before the proxy adds its own.
        self._heartwood_client_body = dict(data)
""",
    )
    source = replace_once(
        source,
        _CALL_ID,
        """
        from litellm.proxy.heartwood_request_accounting import (
            RequestAccounting, admit, bound_worker_request, fresh_call_id, is_worker,
            output_limit, token_hash, worker_transport_refusal, worst_case_cost,
        )
        from litellm.proxy.heartwood_proxy_routes import REQUEST_ACCOUNTING, start_deadline

        accounting = request.scope.get(REQUEST_ACCOUNTING)
        worker = route_type == "acompletion" and is_worker(user_api_key_dict.metadata)
        if isinstance(accounting, RequestAccounting):
            litellm_call_id = accounting.call_id
        elif worker:
            litellm_call_id = fresh_call_id()
        else:
            litellm_call_id = resolve_litellm_call_id(request.headers.get("x-litellm-call-id"))
        self.data["litellm_call_id"] = litellm_call_id
""",
    )
    source = replace_once(
        source,
        _LOGGING_OBJECT,
        """
        if worker and accounting is None:
            # Set up logging before admitting so setup errors leave no durable row.
            from litellm.proxy.proxy_server import prisma_client

            if prisma_client is None or not user_api_key_dict.api_key:
                raise HTTPException(503, "Worker accounting is unavailable")
            if llm_router is None or not isinstance(aliased_model, str):
                raise HTTPException(503, "Worker accounting is unavailable")
            deployments = llm_router.registry().deployments(aliased_model)
            try:
                worst_case = worst_case_cost(deployments)
                limit = output_limit(deployments)
            except ValueError as error:
                raise HTTPException(503, "The worker model has no declared largest cost") from error
            client = getattr(self, "_heartwood_client_body", None)
            if not isinstance(client, dict):
                raise HTTPException(503, "Worker accounting is unavailable")
            refusal = worker_transport_refusal(
                request.url.query, request.headers.keys()
            ) or bound_worker_request(client, self.data, limit)
            if refusal is not None:
                raise HTTPException(400, refusal)
            admission, accounting = await admit(
                prisma_client.writer_db,
                token_hash(user_api_key_dict.api_key),
                litellm_call_id,
                aliased_model,
                worst_case,
            )
            if admission == "over-budget":
                raise ProxyException(
                    message="ExceededBudget: the worker key's recorded and pending spending"
                    " reached its budget",
                    type=ProxyErrorTypes.budget_exceeded,
                    param=None,
                    code=litellm.budget_exceeded_status_code,
                )
            if admission == "busy":
                raise HTTPException(
                    429,
                    "An earlier request of the worker key is open",
                    headers={"Retry-After": "5"},
                )
            if admission != "admitted":
                raise HTTPException(403, "The worker key cannot admit new requests")
            # No await separates the committed admission from its owner.
            request.scope[REQUEST_ACCOUNTING] = accounting
            start_deadline(request.scope)
        if isinstance(accounting, RequestAccounting):
            logging_obj._heartwood_accounting = accounting
"""
        + _LOGGING_OBJECT,
    )
    source = replace_once(
        source,
        "            llm_call_task: Final = asyncio.create_task("
        "with_proxy_compaction_executor(llm_call, request))\n",
        """
            if accounting := getattr(logging_obj, "_heartwood_accounting", None):
                accounting.dispatched = True
            llm_call_task: Final = asyncio.create_task(
                with_proxy_compaction_executor(llm_call, request)
            )
""",
    )
    source = replace_once(
        source,
        """                    try:
                        asyncio.create_task(
                            logging_obj.dispatch_success_handlers(
""",
        """                    try:
                        from litellm.proxy.heartwood_request_accounting import mark_success

                        mark_success(logging_obj)
                        asyncio.create_task(
                            logging_obj.dispatch_success_handlers(
""",
    )
    source = replace_once(
        source,
        """            ) -> None:
                await ProxyBaseLLMRequestProcessing._run_deferred_stream_guardrails(
""",
        """            ) -> None:
                if logged_on is not None and (
                    accounting := getattr(_captured_logging_obj, "_heartwood_accounting", None)
                ):
                    logged_on._heartwood_accounting = accounting
                await ProxyBaseLLMRequestProcessing._run_deferred_stream_guardrails(
""",
    )
    source = replace_once(
        source,
        """                asyncio.create_task(
                    _as_success_dispatcher(captured_logging_obj).dispatch_success_handlers(
                        _response,
                        cache_hit=cache_hit,
                        start_time=None,
                        end_time=None,
                        prefer_async_handlers=True,
                    )
                )
""",
        """                dispatcher = _as_success_dispatcher(captured_logging_obj)
                dispatch = dispatcher.dispatch_success_handlers(
                    _response,
                    cache_hit=cache_hit,
                    start_time=None,
                    end_time=None,
                    prefer_async_handlers=True,
                )
                if getattr(captured_logging_obj, "_heartwood_accounting", None) is not None:
                    await dispatch
                else:
                    asyncio.create_task(dispatch)
""",
    )
    source = replace_once(
        source,
        "async def _dispatch_disconnect_billing_event("
        "logging_obj: LiteLLMLoggingObj, partial_response: object) -> bool:\n    try:\n",
        """async def _dispatch_disconnect_billing_event(
    logging_obj: LiteLLMLoggingObj, partial_response: object,
) -> bool:
    if getattr(logging_obj, "_heartwood_accounting", None) is not None:
        logging_obj._heartwood_partial_disconnect = True
    try:
""",
    )
    write_source(processing, source)
    writer = proxy / "db" / "db_spend_update_writer.py"
    source = replace_once(
        writer.read_text(encoding="utf-8"),
        _UPDATE_SPEND,
        _UPDATE_SPEND
        + """
        from litellm.litellm_core_utils.core_helpers import get_litellm_metadata_from_kwargs
        from litellm.proxy.heartwood_request_accounting import AccountingProducer, is_worker

        worker_metadata = get_litellm_metadata_from_kwargs(kwargs=kwargs or {})
        producer = (kwargs or {}).get("_heartwood_producer")
        worker = isinstance(producer, AccountingProducer) or is_worker(
            worker_metadata.get("user_api_key_metadata")
        )
""",
    )
    source = replace_once(
        source,
        _RECORD_SPEND,
        """
            if isinstance(producer, AccountingProducer):
                from litellm.proxy.spend_tracking.spend_tracking_utils import (
                    configured_spend_logs_metadata_fields,
                    spend_log_row_with_retained_metadata,
                )
                from litellm.proxy.utils import accounting_only_spend_log
                from litellm.repositories.table_repositories import SpendLogsRepository

                if (
                    prisma_client is None
                    or not isinstance(hashed_token, str)
                    or "accounting_payload" not in payload
                ):
                    return False
                row = payload if keep_spend_logs else accounting_only_spend_log(payload)
                retained = configured_spend_logs_metadata_fields()
                row = spend_log_row_with_retained_metadata(row, retained)
                if await SpendLogsRepository(prisma_client).insert_with_deliveries([
                    prisma_client.jsonify_object({
                        **row,
                        "heartwood_request_id": producer.request.call_id,
                        "heartwood_worker_token": hashed_token,
                    }),
                ]) != 1:
                    return False
                producer.deliveries += 1
            elif not await self._record_spend_log(
                payload=payload,
                prisma_client=prisma_client,
                disable_spend_logs=not keep_spend_logs,
                llm_router=llm_router,
            ):
                return False
""",
    )
    source = replace_once(
        source,
        """            return True

    async def _record_spend_log(
""",
        """            return not worker

    async def _record_spend_log(
""",
    )
    write_source(writer, source)


def patch_model_connections(transports: Path) -> None:
    """Bound each connection of the aiohttp transport apart from the request timeout.

    An attempt that reaches the bound established no connection, so nothing reached the
    backend: it fails as a refused connection fails, with a connection error. aiohttp also
    reports a wait for a pooled connection that reaches the call's pool timeout as a
    connection timeout, which then fails the same way.
    """
    transport = transports / "aiohttp_transport.py"
    source = replace_once(
        transport.read_text(encoding="utf-8"),
        "from litellm.types.llms.base import LiteLLMBaseModel\n",
        "from litellm.types.llms.base import LiteLLMBaseModel\n"
        "from litellm.llms.custom_httpx.heartwood_model_connections import (\n"
        "    ConnectionNotEstablishedError,\n"
        "    bounded_connect,\n"
        ")\n",
    )
    source = replace_once(
        source,
        "                sock_connect=timeout.connect,\n",
        "                sock_connect=bounded_connect(timeout.connect),\n",
    )
    # aiohttp's connect limit covers the name resolution and every address of the host,
    # and also the wait for a pooled connection.
    source = replace_once(
        source,
        "                connect=timeout.pool,\n",
        "                connect=bounded_connect(timeout.pool),\n",
    )
    source = replace_once(
        source,
        "    except Exception as exc:\n        mapped_exc: type[Exception] | None = None\n",
        "    except aiohttp.ConnectionTimeoutError as exc:\n"
        "        raise ConnectionNotEstablishedError(str(exc)) from exc\n"
        "    except Exception as exc:\n        mapped_exc: type[Exception] | None = None\n",
    )
    write_source(transport, source)


def patch_success_dispatch(core: Path) -> None:
    """Register success before a streaming or deferred callback escapes the route."""
    streaming = core / "streaming_handler.py"
    source = replace_once(
        streaming.read_text(encoding="utf-8"),
        _STREAM_SUCCESS,
        """
                from litellm.proxy.heartwood_request_accounting import mark_success

                mark_success(self.logging_obj)
"""
        + _STREAM_SUCCESS,
    )
    source = replace_once(
        source,
        "    def chunk_creator(self, chunk: Any):\n",
        """    def chunk_creator(self, chunk: Any):
        if self.received_finish_reason is None:
            self._heartwood_final_usage_start = len(self.chunks)
""",
    )
    source = replace_once(
        source,
        """        except (httpx.ReadError, httpx.RemoteProtocolError) as e:
            if self.received_finish_reason is None:
                await self.aclose()
                self._log_stream_failure_and_raise(e)
            return await self._finalize_completed_stream(cache_hit=cache_hit)
""",
        """        except (httpx.ReadError, httpx.RemoteProtocolError) as e:
            if self.received_finish_reason is None:
                await self.aclose()
                self._log_stream_failure_and_raise(e)
            if getattr(self.logging_obj, "_heartwood_accounting", None) is not None:
                self._heartwood_stream_interrupted = True
            return await self._finalize_completed_stream(cache_hit=cache_hit)
""",
    )
    source = replace_once(
        source,
        "            complete_streaming_response: Final = "
        "await self._async_build_complete_streaming_response()\n",
        """            from litellm.proxy.heartwood_request_accounting import (
                has_reported_chat_usage,
            )

            # Keep provider evidence through deferred dispatch, which may use a different logger.
            first = getattr(self, "_heartwood_final_usage_start", len(self.chunks))
            provider_usage = next(
                (usage for chunk in reversed(self.chunks[first:])
                 if (usage := chunk_usage(chunk)) is not None),
                None,
            )
            terminal_usage = has_reported_chat_usage(provider_usage)
            self.logging_obj._heartwood_interrupted_without_usage = (
                getattr(self, "_heartwood_stream_interrupted", False) and not terminal_usage
            )
            complete_streaming_response: Final = (
                await self._async_build_complete_streaming_response()
            )
            if isinstance(complete_streaming_response, ModelResponse):
                billed_usage = getattr(complete_streaming_response, "usage", None)
                terminal_usage = terminal_usage and (
                    getattr(billed_usage, "prompt_tokens", None) == provider_usage.prompt_tokens
                    and getattr(billed_usage, "completion_tokens", None)
                    == provider_usage.completion_tokens
                )
                set_hidden_param(
                    complete_streaming_response, "heartwood_terminal_usage", terminal_usage,
                )
""",
    )
    write_source(streaming, source)
    logging = core / "litellm_logging.py"
    source = replace_once(
        logging.read_text(encoding="utf-8"),
        """
    def mark_async_success_log_enqueued(self) -> None:
        self._async_success_enqueued = True
""",
        """
    def mark_async_success_log_enqueued(self) -> None:
        from litellm.proxy.heartwood_request_accounting import mark_success

        mark_success(self)
        self._async_success_enqueued = True
""",
    )
    source = replace_once(
        source,
        """
            self.model_call_details["has_dispatched_final_stream_success"] = True

        litellm_params: Final = self.model_call_details.get("litellm_params", {}) or {}
""",
        """
            self.model_call_details["has_dispatched_final_stream_success"] = True
            from litellm.proxy.heartwood_request_accounting import mark_success

            mark_success(self)

        litellm_params: Final = self.model_call_details.get("litellm_params", {}) or {}
""",
    )
    source = replace_once(
        source,
        _CALLBACK_DETAILS,
        """
                    if accounting := getattr(self, "_heartwood_accounting", None):
                        from litellm.proxy.hooks.proxy_track_cost_callback import _ProxyDBLogger

                        if isinstance(callback, _ProxyDBLogger) and (
                            not self.stream
                            or "async_complete_streaming_response" in model_call_details
                        ):
                            model_call_details = {
                                **model_call_details,
                                "_heartwood_producer": accounting.success,
                                "_heartwood_terminal_success": (
                                    not getattr(self, "_heartwood_partial_disconnect", False)
                                    and getattr(self, "_heartwood_attempt_is_priced", False)
                                    and getattr(self, "_heartwood_attempt_has_usage", False)
                                ),
                            }
"""
        + _CALLBACK_DETAILS,
    )
    source = replace_once(
        source,
        "            self._add_failed_attempts_spend("
        "self._add_continued_partial_spend(complete_streaming_response))\n\n"
        """\
            self._merge_hidden_params_from_response_into_metadata(complete_streaming_response)
""",
        """            if getattr(self, "_heartwood_accounting", None) is not None:
                self._heartwood_attempt_has_usage = (
                    get_hidden_params_dict(complete_streaming_response).get(
                        "heartwood_terminal_usage"
                    ) is True
                )
                self._heartwood_attempt_is_priced = self._heartwood_price_is_known(
                    complete_streaming_response,
                    self.model_call_details.get("response_cost"),
                    start_time,
                    end_time,
                )
            self._add_failed_attempts_spend(
                self._add_continued_partial_spend(complete_streaming_response)
            )

            self._merge_hidden_params_from_response_into_metadata(complete_streaming_response)
""",
    )
    # Capture the nonstreaming attempt before the upstream retry-charge sum, too.
    start = source.index("    def _process_hidden_params_and_response_cost(")
    end = source.index("    async def _prepare_baseline_cache_estimate(", start)
    pricing = source[start:end]
    pricing = replace_once(
        pricing,
        "        if self.finalized_cost is not None:\n",
        "        add_failed_attempts = False\n        if self.finalized_cost is not None:\n",
    )
    add_spend = (
        "            self._add_failed_attempts_spend("
        "get_usage_object(completion_response=logging_result))\n"
    )
    if pricing.count(add_spend) != 3:
        raise ValueError("LiteLLM response-cost aggregation no longer matches the pinned source")
    pricing = pricing.replace(add_spend, "            add_failed_attempts = True\n")
    pricing = replace_once(
        pricing,
        "        if not build_logging_payload:\n",
        """        if (
            not self.stream
            and getattr(self, "_heartwood_accounting", None) is not None
            and not hasattr(self, "_heartwood_attempt_is_priced")
        ):
            from litellm.proxy.heartwood_request_accounting import has_reported_chat_usage

            self._heartwood_attempt_has_usage = has_reported_chat_usage(
                getattr(logging_result, "usage", None)
            )
            self._heartwood_attempt_is_priced = (
                add_failed_attempts and self._heartwood_price_is_known(
                    logging_result, self.model_call_details.get("response_cost"),
                    start_time, end_time,
                )
            )
        if add_failed_attempts:
            self._add_failed_attempts_spend(get_usage_object(completion_response=logging_result))

        if not build_logging_payload:
""",
    )
    source = source[:start] + pricing + source[end:]
    source = replace_once(
        source,
        "        billed_by_continuation: Final = self._stash_billed_by_continuation\n",
        """        self.__dict__.pop("_heartwood_attempt_is_priced", None)
        self.__dict__.pop("_heartwood_attempt_has_usage", None)
        self.__dict__.pop("_heartwood_original_quote", None)
        self.__dict__.pop("_heartwood_assembled_stream_failure", None)
        self.__dict__.pop("_heartwood_interrupted_without_usage", None)
        self.__dict__.pop("_heartwood_partial_disconnect", None)
        billed_by_continuation: Final = self._stash_billed_by_continuation
""",
    )
    source = replace_once(
        source,
        "            additional_response_cost: Final[object] = self.model_call_details.get("
        '"additional_response_cost")\n',
        """            if getattr(self, "_heartwood_accounting", None) is not None:
                self._heartwood_original_quote = (result, response_cost)
            additional_response_cost: Final[object] = self.model_call_details.get(
                "additional_response_cost"
            )
""",
    )
    source = replace_once(
        source,
        '        self.model_call_details.pop("response_cost_failure_debug_information", None)\n\n'
        "        resolved_cache_hit: Final = ",
        """        self.model_call_details.pop("response_cost_failure_debug_information", None)
        self.__dict__.pop("_heartwood_original_quote", None)

        resolved_cache_hit: Final = """,
    )
    source = replace_once(
        source,
        '                return self._recorded_response_cost(hidden_params["response_cost"])\n',
        """                if getattr(self, "_heartwood_accounting", None) is not None:
                    self._heartwood_original_quote = (result, hidden_params["response_cost"])
                return self._recorded_response_cost(hidden_params["response_cost"])
""",
    )
    source = replace_once(
        source,
        "    def record_assembled_response_for_failure(self, assembled: ModelResponse) -> None:\n",
        """    def record_assembled_response_for_failure(
        self, assembled: ModelResponse, pricing_logger: "Logging | None" = None,
    ) -> None:
""",
    )
    source = replace_once(
        source,
        "        if isinstance(usage, Usage):\n"
        "            self.record_partial_usage_for_failure("
        "usage, self.response_cost_calculator(result=assembled) or 0.0)\n",
        """        self._heartwood_assembled_stream_failure = False
        if isinstance(usage, Usage):
            serving_logger = pricing_logger if pricing_logger is not None else self
            cost = serving_logger.response_cost_calculator(result=assembled)
            self.record_partial_usage_for_failure(usage, cost or 0.0)

            if (
                getattr(self, "_heartwood_accounting", None) is not None
                and get_hidden_params_dict(assembled).get("heartwood_terminal_usage") is True
            ):
                self._heartwood_assembled_stream_failure = (
                    serving_logger._heartwood_price_is_known(
                        assembled, cost, serving_logger.start_time, datetime.datetime.now(),
                    )
                )

    def _heartwood_price_is_known(
        self, result: object, cost: object, start_time: dt_object, end_time: dt_object,
    ) -> bool:
        quote = getattr(self, "_heartwood_original_quote", None)
        if quote is not None:
            if quote[0] is not result:
                response_id = getattr(result, "id", None)
                if not response_id or response_id != getattr(quote[0], "id", None):
                    return False
            cost = quote[1]
        if (
            not isinstance(cost, (int, float))
            or isinstance(cost, bool)
            or not 0 <= cost < math.inf
        ):
            return False
        if cost > 0:
            return True
        try:
            payload = self._build_standard_logging_payload(
                result, start_time, end_time, isolate_call_details=True,
            )
            return payload is not None and self._response_price_is_known(result, cost, payload)
        except Exception:
            # An unavailable pricing proof must not interrupt the spend callback.
            return False
""",
    )
    write_source(logging, source)


def patch_cost_callbacks(proxy: Path) -> None:
    """Confirm producers only after their ledger enqueues succeeded."""
    callback = proxy / "hooks" / "proxy_track_cost_callback.py"
    source = replace_once(
        callback.read_text(encoding="utf-8"),
        "\n        if self.spend_event_producer is None or not is_offloadable_success("
        'response_obj, kwargs.get("call_type")):\n',
        """
        from litellm.proxy.heartwood_request_accounting import (
            AccountingProducer,
            release_producer,
        )

        if isinstance(producer := kwargs.get("_heartwood_producer"), AccountingProducer):
            try:
                await self._PROXY_track_cost_callback(
                    dict(kwargs), response_obj, start_time, end_time
                )
            finally:
                await release_producer(producer)
            return
        if self.spend_event_producer is None or not is_offloadable_success(
            response_obj, kwargs.get("call_type")
        ):
""",
    )
    source = replace_once(
        source,
        """
                    if charged_cost is None:
                        return

                    # update cache (fire-and-forget for backward compat:
""",
        """
                    if charged_cost is None:
                        return

                    from litellm.proxy.heartwood_request_accounting import AccountingProducer

                    producer = kwargs.get("_heartwood_producer")
                    if (
                        isinstance(producer, AccountingProducer)
                        and kwargs.get("_heartwood_terminal_success") is True
                    ):
                        await producer.request.finish_success()

                    # update cache (fire-and-forget for backward compat:
""",
    )
    source = replace_once(
        source,
        """
        await self._write_failure_spend_rows(
            completed_cost=completed_cost,
""",
        """
        spend_rows = _failure_spend_rows(
            cast("Mapping[str, object]", request_data),
            recovered_response_cost,
            failure_snapshot_with_late_guardrails,
            self._deployment_lookup,
        )
        await self._write_failure_spend_rows(
            completed_cost=completed_cost,
""",
    )
    source = replace_once(
        source,
        "\n            spend_rows=_failure_spend_rows(\n"
        '                cast("Mapping[str, object]", request_data),  '
        "# cast-ok: request dict, copied per row below\n"
        "                recovered_response_cost,\n"
        "                failure_snapshot_with_late_guardrails,\n"
        "                self._deployment_lookup,\n"
        "            ),\n"
        "        )\n",
        """
            spend_rows=spend_rows,
        )
        if (
            isinstance(producer, AccountingProducer)
            and producer.deliveries == len(spend_rows)
            and request_data.get("_heartwood_interrupted_without_usage") is not True
            and request_data.get("_heartwood_unproven_assembled_failure") is not True
            and (
                (
                    completed_cost
                    and request_data.get("_heartwood_proven_nonstream_response") is True
                )
                or rejected_before_provider
                or request_data.get("_heartwood_completed_response") is True
            )
        ):
            await producer.request.finish(producer)
""",
    )
    source = replace_once(
        source,
        "        tracking_disabled: Final = ProxyUpdateSpend.disable_spend_updates()\n",
        """
        from litellm.proxy.heartwood_request_accounting import AccountingProducer

        producer = request_data.get("_heartwood_producer")
        rejected_before_provider = (
            isinstance(producer, AccountingProducer)
            and request_data.get("_heartwood_rejected_before_provider") is True
        )
        tracking_disabled: Final = ProxyUpdateSpend.disable_spend_updates()
""",
    )
    source = replace_once(
        source,
        "            and RouteChecks.is_dashboard_session_info_route("
        "request_route, user_api_key_dict.team_id)\n        ):\n            return\n",
        """            and RouteChecks.is_dashboard_session_info_route(
                request_route, user_api_key_dict.team_id
            )
        ):
            if (
                isinstance(producer, AccountingProducer)
                and rejected_before_provider
                and not completed_cost
                and failure_row_response_cost(request_data) == 0
                and not _billed_failed_attempts(request_data)
            ):
                await producer.request.finish(producer)
            return
""",
    )
    write_source(callback, source)
    utils = proxy / "utils.py"
    source = replace_once(
        utils.read_text(encoding="utf-8"),
        """
                        hook_result = await _callback.async_post_call_failure_hook(
                            request_data=request_data,
                            user_api_key_dict=user_api_key_dict,
                            original_exception=original_exception,
                            traceback_str=redacted_traceback_str,
                        )
""",
        """
                        from litellm.proxy.heartwood_request_accounting import RequestAccounting
                        from litellm.proxy.hooks.proxy_track_cost_callback import (
                            _ProxyDBLogger,
                            is_pre_routing_rejection,
                        )

                        worker_accounting = getattr(logging_obj, "_heartwood_accounting", None)
                        if (
                            isinstance(_callback, _ProxyDBLogger)
                            and isinstance(logging_obj, Logging)
                            and isinstance(worker_accounting, RequestAccounting)
                        ):
                            accounting_data = {
                                **request_data,
                                "_heartwood_producer": worker_accounting.register(),
                                "_heartwood_interrupted_without_usage": getattr(
                                    logging_obj, "_heartwood_interrupted_without_usage", False
                                ),
                                "_heartwood_unproven_assembled_failure": getattr(
                                    logging_obj, "_heartwood_assembled_stream_failure", None
                                ) is False,
                                "_heartwood_proven_nonstream_response": (
                                    not logging_obj.stream
                                    and getattr(logging_obj, "_heartwood_attempt_is_priced", False)
                                    and getattr(logging_obj, "_heartwood_attempt_has_usage", False)
                                ),
                                "_heartwood_rejected_before_provider": (
                                    not _provider_billed_the_failure(original_exception)
                                    and not _reached_deployment(logging_obj)
                                    and (
                                        not worker_accounting.dispatched
                                        or is_pre_routing_rejection(
                                            original_exception, request_data
                                        )
                                    )
                                ),
                                "_heartwood_completed_response": (
                                    getattr(
                                        logging_obj, "_heartwood_assembled_stream_failure", False
                                    )
                                    or (
                                        worker_accounting.success is not None
                                        and logging_obj.async_success_log_enqueued
                                    )
                                ),
                            }
                        else:
                            accounting_data = request_data
                        try:
                            hook_result = await _callback.async_post_call_failure_hook(
                                request_data=accounting_data,
                                user_api_key_dict=user_api_key_dict,
                                original_exception=original_exception,
                                traceback_str=redacted_traceback_str,
                            )
                        finally:
                            from litellm.proxy.heartwood_request_accounting import (
                                release_producer,
                            )

                            await release_producer(accounting_data.get("_heartwood_producer"))
""",
    )
    source = replace_once(
        source,
        "            case (ModelResponse() as assembled, *_):\n"
        "                logging_obj.record_assembled_response_for_failure(assembled)\n",
        """            case (ModelResponse() as assembled, _, Logging() as served_on) if getattr(
                logging_obj, "_heartwood_accounting", None
            ) is not None:
                served_on._heartwood_accounting = logging_obj._heartwood_accounting
                logging_obj.record_assembled_response_for_failure(
                    assembled, pricing_logger=served_on,
                )
            case (ModelResponse() as assembled, *_):
                logging_obj.record_assembled_response_for_failure(assembled)
""",
    )
    source = replace_once(
        source,
        "            asyncio.create_task(_deferred_cb(*_args))\n",
        """            if getattr(logging_obj, "_heartwood_accounting", None) is not None:
                from litellm.responses.streaming_iterator import spawn_logging_task

                logging_obj.mark_async_success_log_enqueued()
                spawn_logging_task(
                    asyncio.get_running_loop(),
                    _deferred_cb(*_args),
                    task_name="deferred stream logging",
                )
            else:
                asyncio.create_task(_deferred_cb(*_args))
""",
    )
    write_source(utils, source)


def apply(package: Path, inputs: Path) -> None:
    """Install the accounting routes, lifecycle hooks, and overlay modules."""
    proxy = package / "proxy"
    server = proxy / "proxy_server.py"
    source = server.read_text(encoding="utf-8")
    if "from litellm.proxy.heartwood_request_accounting import install" in source:
        raise ValueError("The platform's request accounting is already installed")
    source = replace_once(
        source,
        _STARTUP,
        """
    from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider
    from litellm.llms.custom_httpx.heartwood_model_connections import (
        connect_timeout,
        covered_vertex_provider,
        require_covered,
    )
    from litellm.llms.vertex_ai.common_utils import get_vertex_ai_model_route
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    from litellm.proxy.heartwood_request_accounting import install

    connect_timeout()
    # Only the aiohttp transport bounds connections, and only some providers use it.
    if not AsyncHTTPHandler.should_use_aiohttp_transport():
        raise RuntimeError("The platform proxy requires LiteLLM's aiohttp transport")
    def heartwood_provider(parameters: Mapping[str, object]) -> str:
        model, provider, _, _ = get_llm_provider(
            model=str(parameters.get("model")),
            custom_llm_provider=parameters.get("custom_llm_provider"),
            api_base=parameters.get("api_base"),
        )
        return covered_vertex_provider(
            provider, lambda: get_vertex_ai_model_route(model, parameters).value
        )

    require_covered(llm_model_list or [], heartwood_provider)
    if prisma_client is None:
        raise RuntimeError("The platform proxy requires an accounting database")
    await install(prisma_client.writer_db)
"""
        + _STARTUP,
    )
    source = replace_once(
        source,
        _ROUTERS,
        """
from litellm.proxy.heartwood_proxy_routes import WorkerAccountingMiddleware, drain_routes

app.add_middleware(WorkerAccountingMiddleware)
app.include_router(drain_routes(
    lambda: None if prisma_client is None else prisma_client.writer_db,
    lambda: master_key,
))
"""
        + _ROUTERS,
    )
    write_source(server, source)
    key_management = proxy / "management_endpoints" / "key_management_endpoints.py"
    source = replace_once(
        key_management.read_text(encoding="utf-8"),
        '    response["soft_budget"] = data.soft_budget  '
        "# include the user-input soft budget in the response\n",
        """
    # An upsert of an existing key may return it without firing the INSERT trigger.
    if prisma_client is not None and data.key is not None:
        from litellm.proxy.heartwood_request_accounting import creation_fenced

        if await creation_fenced(prisma_client.writer_db, hash_token(token=data.key)):
            raise HTTPException(409, "Key creation is fenced")

    response["soft_budget"] = data.soft_budget  # include the user-input soft budget in the response
""",
    )
    write_source(key_management, source)
    usage_model = package / "types" / "utils.py"
    source = replace_once(
        usage_model.read_text(encoding="utf-8"),
        "class Usage(SafeAttributeModel, CompletionUsage):\n",
        "class Usage(SafeAttributeModel, CompletionUsage):\n"
        "    _heartwood_has_reported_counts: bool = PrivateAttr(False)\n",
    )
    source = replace_once(
        source,
        "            prompt_tokens_details=_prompt_tokens_details or None,\n        )\n",
        """            prompt_tokens_details=_prompt_tokens_details or None,
        )
        self._heartwood_has_reported_counts = all(
            type(value) is int and value >= 0 for value in (prompt_tokens, completion_tokens)
        )
""",
    )
    source = replace_once(
        source,
        "                dump: Final = (\n"
        '                    kwargs["usage"].model_dump() '
        'if hasattr(kwargs["usage"], "model_dump") '
        'else kwargs["usage"].dict()\n'
        "                )\n"
        "                usage_to_set = Usage(**dump)\n",
        '                usage_to_set = _normalize_model_response_usage(kwargs["usage"])\n',
    )
    source = replace_once(
        source,
        '    dump: Final = usage.model_dump() if hasattr(usage, "model_dump") else usage.dict()\n'
        "    return Usage(**dump)\n",
        """    dump: Final = usage.model_dump() if hasattr(usage, "model_dump") else usage.dict()
    normalized = Usage(**dump)
    if isinstance(usage, Usage):
        normalized._heartwood_has_reported_counts = (
            usage._heartwood_has_reported_counts and not isinstance(usage, UnreportedUsage)
        )
    return normalized
""",
    )
    write_source(usage_model, source)
    patch_ledger(package / "repositories")
    patch_worker_calls(proxy)
    patch_success_dispatch(package / "litellm_core_utils")
    patch_cost_callbacks(proxy)
    patch_model_connections(package / "llms" / "custom_httpx")
    for module in ("request_accounting", "proxy_routes"):
        copyfile(inputs / f"{module}.py", proxy / f"heartwood_{module}.py")
    copyfile(
        inputs / "model_connections.py",
        package / "llms" / "custom_httpx" / "heartwood_model_connections.py",
    )


if __name__ == "__main__":
    apply(Path(sysconfig.get_path("purelib")) / "litellm", Path(__file__).parent)
