"""The twelve-tool stdio MCP surface."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .constants import SCHEMA_VERSION, rules_for
from .errors import CollectiveError
from .queries import Reader
from .repository import Repository
from .service import Service


def build_server(repository: Repository, vendor: str) -> MCPServer:
    service = Service(repository)
    reader = Reader(service)
    server = MCPServer("collective", instructions=rules_for(vendor))

    async def invoke(function, *args, **kwargs) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(partial(function, *args, **kwargs))
        except CollectiveError as exc:
            envelope = {
                "ok": False,
                "schema_version": SCHEMA_VERSION,
                "now": service.now(),
                "self": None,
                "error": exc.as_dict(),
            }
            raise ToolError(json.dumps(envelope, separators=(",", ":"))) from exc
        return {
            "ok": True,
            "schema_version": SCHEMA_VERSION,
            "now": service.now(),
            "self": None,
            "data": data,
        }

    @server.tool(structured_output=True)
    async def board_register(
        goal: str,
        op_id: str,
        capabilities: list[Literal["code", "review", "research_web"]] | None = None,
        accepting_work: bool = False,
        worktree: str | None = None,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Register your goal. Capabilities: code, review, research_web; omit if none fit.

        Hook-injected context_token is reserved; omit it.
        """
        return await invoke(
            service.register,
            context_token or "",
            vendor,
            goal=goal,
            capabilities=capabilities or [],
            accepting_work=accepting_work,
            operation_id=op_id,
            worktree=worktree,
        )

    @server.tool(structured_output=True)
    async def board_read(
        view: str,
        cursor: str | None = None,
        limit: int = 20,
        include_closed: bool = False,
        include_delivered: bool = False,
        include_released: bool = False,
        thread_id: int | None = None,
        request_id: int | None = None,
        session_id: str | None = None,
        message_id: int | None = None,
        status: str | None = None,
        capability: str | None = None,
        requester_id: str | None = None,
        worker_id: str | None = None,
        owner_id: str | None = None,
        kind: str | None = None,
        sender_id: str | None = None,
        scope: str | None = None,
        target: str | None = None,
        eligible_only: bool = False,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Read a bounded board view. Reads never acknowledge messages or accept work."""
        return await invoke(
            reader.read,
            token=context_token,
            vendor=vendor if context_token else None,
            view=view,
            cursor=cursor,
            limit=limit,
            include_closed=include_closed,
            include_delivered=include_delivered,
            include_released=include_released,
            thread_id=thread_id,
            request_id=request_id,
            session_id=session_id,
            message_id=message_id,
            status=status,
            capability=capability,
            requester_id=requester_id,
            worker_id=worker_id,
            owner_id=owner_id,
            kind=kind,
            sender_id=sender_id,
            scope=scope,
            target=target,
            eligible_only=eligible_only,
        )

    @server.tool(structured_output=True)
    async def board_post(
        kind: str,
        body: str,
        op_id: str,
        ref: str | None = None,
        thread_id: int | None = None,
        subject: str | None = None,
        reply_to: int | None = None,
        to: list[str] | str | None = None,
        ack_required: bool = False,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Post a note/question/reply. Text never assigns work or changes task state."""
        return await invoke(
            service.post,
            context_token or "",
            vendor,
            operation_id=op_id,
            kind=kind,
            body=body,
            ref=ref,
            thread_id=thread_id,
            subject=subject,
            reply_to=reply_to,
            to=to,
            ack_required=ack_required,
        )

    @server.tool(structured_output=True)
    async def board_ack(
        message_ids: list[int], op_id: str, context_token: str | None = None
    ) -> dict[str, Any]:
        """Acknowledge addressed messages. Acknowledgment never accepts a task."""
        return await invoke(service.acknowledge, context_token or "", vendor, message_ids, op_id)

    @server.tool(structured_output=True)
    async def board_request(
        action: str,
        op_id: str,
        request_id: int | None = None,
        capability: str | None = None,
        brief: str | None = None,
        deliverable: str | None = None,
        scope: dict[str, Any] | None = None,
        thread_id: int | None = None,
        subject: str | None = None,
        offer_window_s: int = 3600,
        execution_timeout_s: int = 600,
        expected_revision: int | None = None,
        reason: str | None = None,
        attempt_id: int | None = None,
        review: str | None = None,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Create/control/review bounded work. Result success requires requester review."""
        values = {
            "request_id": request_id,
            "capability": capability,
            "brief": brief,
            "deliverable": deliverable,
            "scope": scope,
            "thread_id": thread_id,
            "subject": subject,
            "offer_window_s": offer_window_s,
            "execution_timeout_s": execution_timeout_s,
            "expected_revision": expected_revision,
            "reason": reason,
            "attempt_id": attempt_id,
            "review": review,
        }
        return await invoke(
            service.request,
            context_token or "",
            vendor,
            operation_id=op_id,
            action=action,
            **values,
        )

    @server.tool(structured_output=True)
    async def board_offer(
        request_id: int,
        action: str,
        op_id: str,
        body: str | None = None,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Offer help on an open request. An offer never starts or accepts work."""
        return await invoke(
            service.offer,
            context_token or "",
            vendor,
            request_id=request_id,
            action=action,
            operation_id=op_id,
            body=body,
        )

    @server.tool(structured_output=True)
    async def board_award(
        request_id: int,
        offer_id: int,
        expected_revision: int,
        op_id: str,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Requester atomically selects one offer; selected worker must still start."""
        return await invoke(
            service.award,
            context_token or "",
            vendor,
            request_id=request_id,
            offer_id=offer_id,
            expected_revision=expected_revision,
            operation_id=op_id,
        )

    @server.tool(structured_output=True)
    async def board_task(
        attempt_id: int,
        action: str,
        expected_revision: int,
        op_id: str,
        body: str | None = None,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Operate current awarded work. Check controls before external side effects."""
        return await invoke(
            service.task,
            context_token or "",
            vendor,
            attempt_id=attempt_id,
            action=action,
            expected_revision=expected_revision,
            operation_id=op_id,
            body=body,
        )

    @server.tool(structured_output=True)
    async def board_claim(
        resources: list[dict[str, str]],
        op_id: str,
        attempt_id: int | None = None,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve every requested logical resource or none of them."""
        return await invoke(
            service.claim,
            context_token or "",
            vendor,
            requested=resources,
            operation_id=op_id,
            attempt_id=attempt_id,
        )

    @server.tool(structured_output=True)
    async def board_release(
        op_id: str,
        resources: list[dict[str, str]] | None = None,
        all: bool = False,
        context_token: str | None = None,
    ) -> dict[str, Any]:
        """Release caller-owned reservations. Safe after the session closes."""
        return await invoke(
            service.release,
            context_token or "",
            vendor,
            operation_id=op_id,
            requested=resources,
            all_claims=all,
        )

    @server.tool(structured_output=True)
    async def board_heartbeat(context_token: str | None = None) -> dict[str, Any]:
        """Observe activity and pending controls. Heartbeat never accepts work."""
        return await invoke(service.heartbeat, context_token or "", vendor)

    @server.tool(structured_output=True)
    async def board_close(
        summary: str, op_id: str, context_token: str | None = None
    ) -> dict[str, Any]:
        """Close presence only after owned and requested work is resolved."""
        return await invoke(
            service.close, context_token or "", vendor, summary=summary, operation_id=op_id
        )

    return server


def run(repository: Repository, vendor: str) -> None:
    build_server(repository, vendor).run(transport="stdio")
