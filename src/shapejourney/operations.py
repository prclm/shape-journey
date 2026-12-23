from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
import uuid

from .api_store import SQLiteStore, StoredResponse


@dataclass(frozen=True)
class ProviderResult:
    provider_request_id: str | None = None
    result_resource_id: str | None = None


class ProviderRejected(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message


class ProviderOutcomeUnknown(Exception):
    def __init__(self, message: str = "The provider request outcome could not be confirmed.") -> None:
        super().__init__(message)


class OperationService:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def submit(
        self,
        idempotency_key: str,
        method: str,
        target_path: str,
        request_fingerprint: str,
        provider_call: Callable[[], ProviderResult],
    ) -> tuple[StoredResponse, bool]:
        operation_id = f"op_{uuid.uuid4().hex}"
        response, replayed = self.store.reserve_operation(
            idempotency_key,
            method,
            target_path,
            request_fingerprint,
            operation_id,
        )
        if not replayed:
            self.execute_reserved(operation_id, provider_call)
        return response, replayed

    def execute_reserved(
        self,
        operation_id: str,
        provider_call: Callable[[], ProviderResult],
    ) -> bool:
        if not self.store.begin_provider_handoff(operation_id):
            return False
        try:
            result = provider_call()
        except ProviderRejected as exc:
            self.store.complete_operation(
                operation_id,
                "failed",
                error_code=exc.code,
                error_message=exc.message,
            )
        except ProviderOutcomeUnknown as exc:
            self.store.complete_operation(
                operation_id,
                "outcome_unknown",
                error_code="provider_outcome_unknown",
                error_message=str(exc),
            )
        except Exception as exc:
            self.store.complete_operation(
                operation_id,
                "outcome_unknown",
                error_code="provider_outcome_unknown",
                error_message="The provider client failed after possible handoff.",
            )
            raise ProviderOutcomeUnknown from exc
        else:
            if not isinstance(result, ProviderResult):
                self.store.complete_operation(
                    operation_id,
                    "outcome_unknown",
                    error_code="invalid_provider_result",
                    error_message="The provider client returned an invalid result.",
                )
            else:
                self.store.complete_operation(
                    operation_id,
                    "succeeded",
                    provider_request_id=result.provider_request_id,
                    result_resource_id=result.result_resource_id,
                )
        return True
