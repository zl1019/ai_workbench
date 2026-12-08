from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping


# Public registration types shared by API and runtime code.
TargetType = Literal["agent", "workflow"]
NodeDefinition = tuple[str, str, str]
RuntimeFactory = Callable[[], Any]
InputNormalizer = Callable[[Mapping[str, Any]], dict[str, Any]]
EngineInputBuilder = Callable[[Mapping[str, Any]], Any]
InputArtifactBuilder = Callable[[Mapping[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ExecutionRegistration:
    target_type: TargetType
    target_id: str
    name: str
    version: str
    runtime: str
    engine_kind: str
    nodes: tuple[NodeDefinition, ...]
    factory: RuntimeFactory
    input_schema: Mapping[str, Any]
    normalize_inputs: InputNormalizer
    build_engine_input: EngineInputBuilder
    build_input_artifact: InputArtifactBuilder
    input_node_id: str = "input"
    review_node_id: str | None = None
    review_source_node_id: str | None = None
    final_node_id: str | None = None

    def public_metadata(self) -> dict[str, Any]:
        return {
            "target_type": self.target_type,
            "target_id": self.target_id,
            "name": self.name,
            "version": self.version,
            "runtime": self.runtime,
            "nodes": [
                {"id": node_id, "name": node_name, "type": node_type}
                for node_id, node_name, node_type in self.nodes
            ],
            "input_schema": dict(self.input_schema),
            "supports_review": self.review_node_id is not None,
        }


class ExecutionRegistry:
    def __init__(self) -> None:
        self._items: dict[tuple[TargetType, str, str], ExecutionRegistration] = {}
        self._latest: dict[tuple[TargetType, str], str] = {}

    def register(self, registration: ExecutionRegistration) -> ExecutionRegistration:
        key = (
            registration.target_type,
            registration.target_id,
            registration.version,
        )
        if key in self._items:
            raise ValueError(
                "duplicate execution registration: "
                f"{registration.target_type}/{registration.target_id}@{registration.version}"
            )
        if not registration.nodes:
            raise ValueError(f"registration has no nodes: {registration.target_id}")
        node_ids = [node_id for node_id, _name, _type in registration.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError(f"registration has duplicate node ids: {registration.target_id}")
        for configured_node in (
            registration.input_node_id,
            registration.review_node_id,
            registration.review_source_node_id,
            registration.final_node_id,
        ):
            if configured_node is not None and configured_node not in node_ids:
                raise ValueError(
                    f"registration references unknown node {configured_node}: {registration.target_id}"
                )
        self._items[key] = registration
        self._latest[(registration.target_type, registration.target_id)] = (
            registration.version
        )
        return registration

    def get(
        self,
        target_type: TargetType,
        target_id: str,
        version: str | None = None,
    ) -> ExecutionRegistration:
        selected_version = version or self._latest.get((target_type, target_id))
        try:
            return self._items[(target_type, target_id, selected_version or "")]
        except KeyError as error:
            suffix = f"@{version}" if version else ""
            raise KeyError(
                f"execution target not found: {target_type}/{target_id}{suffix}"
            ) from error

    def list(self, target_type: TargetType | None = None) -> list[ExecutionRegistration]:
        registrations = [
            self._items[(item_type, item_id, version)]
            for (item_type, item_id), version in self._latest.items()
            if target_type is None or item_type == target_type
        ]
        return sorted(registrations, key=lambda item: (item.target_type, item.name, item.target_id))

    def register_workflow(self, **kwargs: Any) -> ExecutionRegistration:
        return self.register(ExecutionRegistration(target_type="workflow", **kwargs))

    def register_agent(self, **kwargs: Any) -> ExecutionRegistration:
        return self.register(ExecutionRegistration(target_type="agent", **kwargs))

