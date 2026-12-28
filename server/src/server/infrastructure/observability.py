"""Optional, privacy-safe Langfuse tracing for the review pipeline."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

from server.config import get_settings
from server.infrastructure import get_logger

if TYPE_CHECKING:
    from langfuse import Langfuse

logger = get_logger(__name__)
_worker_client: Langfuse | None = None
_initialized = False
_active_client: ContextVar[Langfuse | None] = ContextVar("review_langfuse", default=None)
_reported_failures: set[str] = set()


def _report_failure(operation: str, error: Exception) -> None:
    if operation not in _reported_failures:
        _reported_failures.add(operation)
        logger.warning(
            "langfuse_operation_failed", operation=operation, error_type=type(error).__name__
        )


def get_worker_client() -> Langfuse | None:
    """Initialize only in the Celery child that actually starts review work."""
    global _worker_client, _initialized
    if _initialized:
        return _worker_client
    _initialized = True
    settings = get_settings()
    if not settings.langfuse_tracing_enabled:
        return None
    if not all(
        (settings.langfuse_public_key, settings.langfuse_secret_key, settings.langfuse_base_url)
    ):
        logger.warning("langfuse_configuration_incomplete")
        return None

    try:
        from langfuse import Langfuse, is_langfuse_span

        _worker_client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            base_url=settings.langfuse_base_url,
            environment=settings.app_env,
            should_export_span=is_langfuse_span,
            timeout=2,
        )
    except Exception as error:
        _report_failure("initialize", error)
    return _worker_client


def shutdown_worker_client() -> None:
    global _worker_client
    client, _worker_client = _worker_client, None
    if client is not None:
        try:
            client.shutdown()
        except Exception as error:
            _report_failure("shutdown", error)


@contextmanager
def use_client(client: Langfuse | None) -> Iterator[None]:
    token = _active_client.set(client)
    try:
        yield
    finally:
        _active_client.reset(token)


def tracing_active() -> bool:
    return _active_client.get() is not None


@contextmanager
def observe(
    name: str,
    kind: Literal[
        "span", "chain", "agent", "generation", "embedding", "retriever", "tool"
    ] = "span",
    *,
    review_id: str | None = None,
    **fields: Any,
) -> Iterator[Any]:
    """Record explicitly selected fields and keep raw exceptions out of the SDK."""
    client = _active_client.get()
    if client is None:
        yield None
        return
    try:
        if review_id is not None:
            fields["trace_context"] = {"trace_id": client.create_trace_id(seed=review_id)}
        manager = client.start_as_current_observation(name=name, as_type=kind, **fields)
        observation = manager.__enter__()
    except Exception as error:
        _report_failure("start_observation", error)
        with use_client(None):
            yield None
        return

    try:
        yield observation
    except BaseException as error:
        update(observation, level="ERROR", status_message=type(error).__name__)
        raise
    finally:
        try:
            # Close without passing the exception to OpenTelemetry's default recorder.
            manager.__exit__(None, None, None)
        except Exception as error:
            _report_failure("end_observation", error)


def update(observation: Any, **fields: Any) -> None:
    if observation is not None:
        try:
            observation.update(**fields)
        except Exception as error:
            _report_failure("update_observation", error)


def score(observation: Any, name: str, value: bool, *, trace_level: bool = False) -> None:
    client = _active_client.get()
    if client is not None and observation is not None:
        try:
            trace_id = observation.trace_id
            observation_id = None if trace_level else observation.id
            score_id = sha256(f"{trace_id}:{observation_id}:{name}".encode()).hexdigest()
            client.create_score(
                name=name,
                value=float(value),
                data_type="BOOLEAN",
                score_id=score_id,
                trace_id=trace_id,
                observation_id=observation_id,
            )
        except Exception as error:
            _report_failure("score", error)
