"""Typed data models implementing Factory Contract v1 and polyglot ProductMold schemas."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class OrderKind(str, Enum):
    NEW_PRODUCT = "new_product"
    CHANGE = "change"


class OrderState(str, Enum):
    QUEUED = "queued"
    DISCOVERING = "discovering"
    BUILDING = "building"
    TESTING = "testing"
    DEPLOYING = "deploying"
    LIVE = "live"
    FAILED = "failed"


class DeliveryStatus(str, Enum):
    HANDLED = "handled"
    DEFERRED = "deferred"
    REJECTED = "rejected"


@dataclass
class WorldCredentials:
    mcp_url: str
    factory_token: str
    app_token: str
    expires_at: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WorldCredentials":
        return cls(
            mcp_url=str(data["mcp_url"]),
            factory_token=str(data["factory_token"]),
            app_token=str(data["app_token"]),
            expires_at=data.get("expires_at"),
        )


@dataclass
class ModelGatewayConfig:
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    budget_usd: Optional[float] = None
    models: Optional[List[str]] = None

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["ModelGatewayConfig"]:
        if not data:
            return None
        return cls(
            base_url=data.get("base_url"),
            api_key=data.get("api_key"),
            budget_usd=float(data["budget_usd"]) if data.get("budget_usd") is not None else None,
            models=list(data["models"]) if data.get("models") else None,
        )


@dataclass
class DescribeResponse:
    contract_version: str
    name: str
    version: str
    repo_url: str
    harnesses: List[str]
    models: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SubmitOrderRequest:
    order_id: str
    run_id: str
    kind: OrderKind
    client_name: str
    request_text: str
    world: WorldCredentials
    virtual_now: str
    product_id: Optional[str] = None
    model_gateway: Optional[ModelGatewayConfig] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SubmitOrderRequest":
        return cls(
            order_id=str(data["order_id"]),
            run_id=str(data["run_id"]),
            kind=OrderKind(str(data["kind"])),
            product_id=data.get("product_id"),
            client_name=str(data["client_name"]),
            request_text=str(data["request_text"]),
            world=WorldCredentials.from_dict(data["world"]),
            virtual_now=str(data["virtual_now"]),
            model_gateway=ModelGatewayConfig.from_dict(data.get("model_gateway")),
        )


@dataclass
class SubmitOrderResponse:
    accepted: bool
    product_id: str
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ReleaseRecord:
    product_id: str
    version: str
    repo_url: str
    commit_sha: str
    image_digest: Optional[str] = None
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "product_id": self.product_id,
            "version": self.version,
            "repo_url": self.repo_url,
            "commit_sha": self.commit_sha,
            "notes": self.notes,
        }
        if self.image_digest is not None:
            out["image_digest"] = self.image_digest
        return out


@dataclass
class OrderStatusResponse:
    order_id: str
    state: OrderState
    stage: str
    note: str = ""
    release: Optional[ReleaseRecord] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "order_id": self.order_id,
            "state": self.state.value,
            "stage": self.stage,
            "note": self.note,
        }
        if self.release is not None:
            out["release"] = self.release.to_dict()
        return out


@dataclass
class DeliverRequest:
    product_id: str
    request_id: str
    kind: str
    virtual_now: str
    payload: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DeliverRequest":
        return cls(
            product_id=str(data["product_id"]),
            request_id=str(data["request_id"]),
            kind=str(data["kind"]),
            virtual_now=str(data["virtual_now"]),
            payload=dict(data.get("payload") or {}),
        )


@dataclass
class DeliverResponse:
    request_id: str
    status: DeliveryStatus
    served_by_version: str
    summary: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status.value,
            "served_by_version": self.served_by_version,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DeliverResponse":
        return cls(
            request_id=str(data["request_id"]),
            status=DeliveryStatus(str(data["status"])),
            served_by_version=str(data["served_by_version"]),
            summary=str(data["summary"]),
        )


@dataclass
class MoldDecision:
    key: str
    value: Any
    source: str
    is_default: bool = False
    rationale: str = ""


@dataclass
class MoldRule:
    rule_id: str
    title: str
    description: str
    deterministic: bool = True
    condition: Dict[str, Any] = field(default_factory=dict)
    action: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ServiceToolSpec:
    name: str
    description: str = ""
    mutating: bool = False
    parameters: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ProductMold:
    """Language-agnostic, domain-agnostic versioned specification for a product."""

    product_id: str
    version: str
    client_name: str
    summary: str
    target_language: str = "auto"
    language_rationale: str = ""
    test_language: str = "auto"
    success_metrics: Dict[str, Any] = field(default_factory=dict)
    services: List[ServiceToolSpec] = field(default_factory=list)
    event_kinds: List[str] = field(default_factory=list)
    rules: List[MoldRule] = field(default_factory=list)
    decisions: List[MoldDecision] = field(default_factory=list)
    policy_params: Dict[str, Any] = field(default_factory=dict)
    discovery_transcript: List[Dict[str, str]] = field(default_factory=list)
    change_log: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProductMold":
        raw_services = data.get("services") or []
        parsed_services: List[ServiceToolSpec] = []
        for s in raw_services:
            if isinstance(s, str):
                parsed_services.append(ServiceToolSpec(name=s))
            elif isinstance(s, dict):
                parsed_services.append(ServiceToolSpec(**s))

        return cls(
            product_id=str(data["product_id"]),
            version=str(data["version"]),
            client_name=str(data["client_name"]),
            summary=str(data["summary"]),
            target_language=str(data.get("target_language") or "auto"),
            language_rationale=str(data.get("language_rationale") or ""),
            test_language=str(data.get("test_language") or "auto"),
            success_metrics=dict(data.get("success_metrics") or {}),
            services=parsed_services,
            event_kinds=list(data.get("event_kinds") or []),
            rules=[MoldRule(**r) for r in data.get("rules") or []],
            decisions=[MoldDecision(**d) for d in data.get("decisions") or []],
            policy_params=dict(data.get("policy_params") or {}),
            discovery_transcript=list(data.get("discovery_transcript") or []),
            change_log=list(data.get("change_log") or []),
        )