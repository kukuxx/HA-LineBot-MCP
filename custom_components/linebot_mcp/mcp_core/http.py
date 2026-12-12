"""LINE Bot MCP HTTP endpoints."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from http import HTTPStatus
from typing import get_args

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from aiohttp import web
from aiohttp.web_exceptions import HTTPBadRequest, HTTPNotFound
from aiohttp_sse import sse_response
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.const import CONTENT_TYPE_JSON
from homeassistant.core import HomeAssistant, callback
from mcp import JSONRPCRequest, types
from mcp.server.runner import Connection, TransportContext, serve_connection
from mcp.server.streamable_http import (
    DEFAULT_NEGOTIATED_VERSION,
    MCP_PROTOCOL_VERSION_HEADER,
)
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.shared.message import SessionMessage
from pydantic import TypeAdapter

from .server import MCPServerManager
from .session import Session

from ..const import (
    DOMAIN, 
    SESSION_MANAGER, 
    SERVER_MANAGER,
    SHUTDOWN_EVENT,
)


_LOGGER = logging.getLogger(__name__)
SSE_API = f"/linebotmcp/sse"
MESSAGES_API = f"/linebotmcp/messages/{{session_id}}"
STREAMABLE_API = "/api/linebotmcp"
STREAMABLE_TIMEOUT = 60
KNOWN_MCP_METHODS: frozenset[str] = frozenset(
    request_type.model_fields["method"].default
    for request_type in get_args(types.ClientRequest)
    if "method" in request_type.model_fields
)
JSONRPC_MESSAGE_ADAPTER: TypeAdapter[types.JSONRPCMessage] = TypeAdapter(
    types.JSONRPCMessage
)


@dataclass
class MCPStreams:
    """Pairs of streams used to bridge HTTP requests to the MCP server."""

    read_stream: MemoryObjectReceiveStream[SessionMessage | Exception]
    read_stream_writer: MemoryObjectSendStream[SessionMessage | Exception]
    write_stream: MemoryObjectSendStream[SessionMessage]
    write_stream_reader: MemoryObjectReceiveStream[SessionMessage]

    async def aclose(self) -> None:
        """Close the streams after the MCP request finishes."""
        await self.read_stream.aclose()
        await self.read_stream_writer.aclose()
        await self.write_stream.aclose()
        await self.write_stream_reader.aclose()


@asynccontextmanager
async def create_streams() -> AsyncGenerator[MCPStreams, None]:
    """Create and clean up a pair of MCP message streams."""
    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)
    streams = MCPStreams(
        read_stream=read_stream,
        read_stream_writer=read_stream_writer,
        write_stream=write_stream,
        write_stream_reader=write_stream_reader,
    )
    try:
        yield streams
    finally:
        await streams.aclose()


@callback
def async_register(hass: HomeAssistant) -> None:
    """註冊 HTTP API"""
    hass.http.register_view(LineBotMCPSSEView())
    hass.http.register_view(LineBotMCPMessagesView())
    hass.http.register_view(LineBotMCPStreamableView())


def get_manager(hass: HomeAssistant):
    """獲取 LINE Bot MCP manager"""
    session_manager = hass.data[DOMAIN][SESSION_MANAGER]
    shutdown_event = hass.data[DOMAIN][SHUTDOWN_EVENT]

    if not session_manager or not shutdown_event:
        raise HTTPNotFound(text="LINE Bot MCP server is not configured")
    return session_manager, shutdown_event


async def get_server(hass: HomeAssistant):
    """獲取 LINE Bot MCP server"""
    server_manager = hass.data[DOMAIN][SERVER_MANAGER]
    return await server_manager.get_server()


class LineBotMCPSSEView(HomeAssistantView):
    """LINE Bot MCP SSE 端點"""

    name = f"{DOMAIN}:sse"
    url = SSE_API
    requires_auth = True

    async def get(self, request: web.Request):
        """處理 LINE Bot MCP 的 SSE 訊息"""
        # _LOGGER.warning("headers received: %s", dict(request.headers))
        hass = request.app[KEY_HASS]
        
        try:
            session_manager, shutdown_event = get_manager(hass)
            server = await get_server(hass)  
            options = await hass.async_add_executor_job(
                server.create_initialization_options  # Reads package for version info
            )

            async with (
                create_streams() as streams,
                sse_response(request) as response,
                session_manager.create(Session(streams.read_stream_writer)) as session_id,
            ):
                session_uri = MESSAGES_API.format(session_id=session_id)
                _LOGGER.debug(f"Sending SSE endpoint: {session_uri}")
                await response.send(session_uri, event="endpoint")

                async def sse_reader() -> None:
                    """轉發 MCP 服務器回應給客戶端"""
                    try:
                        async for session_message in streams.write_stream_reader:
                            _LOGGER.debug(f"Sending SSE message: {session_message}")
                            try:
                                with anyio.fail_after(5):
                                    await response.send(
                                        session_message.message.model_dump_json(by_alias=True, exclude_none=True),
                                        event="message",
                                    )
                            except TimeoutError:
                                _LOGGER.warning("Timeout sending SSE message")
                    
                    except anyio.get_cancelled_exc_class():
                        _LOGGER.info("SSE reader cancelled")
                    except Exception as e:
                        _LOGGER.debug(f"SSE reader error: {e}")
                        raise
                
                async def server_runner() -> None:
                    """運行 MCP 伺服器"""
                    try:
                        await server.run(streams.read_stream, streams.write_stream, options)
                    except anyio.get_cancelled_exc_class():
                        _LOGGER.info("Server runner cancelled")
                    except Exception as e:
                        _LOGGER.debug(f"Server runner error: {e}")
                        raise
  
                try:
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(sse_reader)
                        tg.start_soon(server_runner)
                        await shutdown_event.wait()
                        tg.cancel_scope.cancel()
                        await response.send(
                            '{"type": "close", "reason": "server_shutdown"}',
                            event="close"
                        )
                        _LOGGER.debug("Sent close event")
                        
                except* Exception as exc_group:
                    for exc in exc_group.exceptions:
                        _LOGGER.error(f"Task error in session {session_id}: {type(exc).__name__}: {exc}")
                finally:
                    _LOGGER.debug(f"SSE connection for {session_id} is done.")
                
        except Exception as e:
            _LOGGER.error(f"Error handling SSE request: {e}")
            raise HTTPBadRequest(text="Could not handle SSE request") from e
    

class LineBotMCPMessagesView(HomeAssistantView):
    """LINE Bot MCP 訊息端點"""

    name = f"{DOMAIN}:messages"
    url = MESSAGES_API
    requires_auth = True

    async def post(
        self,
        request: web.Request,
        session_id: str,
    ):
        """處理 LINE Bot MCP 的傳入訊息"""
        hass = request.app[KEY_HASS]
        session_manager, _ = get_manager(hass)

        if (session := session_manager.get(session_id)) is None:
            _LOGGER.info(f"Could not find session ID: '{session_id}'")
            raise HTTPNotFound(text=f"Could not find session ID '{session_id}'")
        
        try:
            json_data = await request.json()
            message = JSONRPC_MESSAGE_ADAPTER.validate_python(json_data)
            _LOGGER.debug(f"Received client message: {message}")

            await session.read_stream_writer.send(SessionMessage(message))
            return web.Response(status=200)
        except ValueError as err:
            _LOGGER.info(f"Failed to parse message: {err}")
            raise HTTPBadRequest(text="Could not parse message") from err
        except Exception as e:
            _LOGGER.error(f"Error handling message: {e}")
            raise HTTPBadRequest(text="Could not handle message") from e


class LineBotMCPStreamableView(HomeAssistantView):
    """無狀態 MCP Streamable HTTP 端點。"""

    name = f"{DOMAIN}:streamable"
    url = STREAMABLE_API
    requires_auth = True

    async def post(self, request: web.Request) -> web.StreamResponse:
        """處理單一 MCP JSON-RPC 請求並回傳 JSON-RPC 回應。"""
        if CONTENT_TYPE_JSON not in request.headers.get("accept", ""):
            raise HTTPBadRequest(text=f"Client must accept {CONTENT_TYPE_JSON}")

        if request.content_type != CONTENT_TYPE_JSON:
            raise HTTPBadRequest(text=f"Content-Type must be {CONTENT_TYPE_JSON}")

        try:
            message = JSONRPC_MESSAGE_ADAPTER.validate_python(await request.json())
        except ValueError as err:
            _LOGGER.debug("Failed to parse MCP JSON-RPC message: %s", err)
            raise HTTPBadRequest(text="Request must be a JSON-RPC message") from err

        _LOGGER.debug("Received Streamable HTTP MCP message: %s", message)

        # MCP notifications and responses do not require a response body.
        if not isinstance(message, JSONRPCRequest):
            return web.Response(status=HTTPStatus.ACCEPTED)

        if message.method not in KNOWN_MCP_METHODS:
            error_response = types.JSONRPCError(
                jsonrpc="2.0",
                id=message.id,
                error=types.ErrorData(
                    code=types.METHOD_NOT_FOUND,
                    message="Method not found",
                    data=message.method,
                ),
            )
            return web.json_response(
                data=error_response.model_dump(by_alias=True, exclude_none=True)
            )

        hass = request.app[KEY_HASS]
        server = await get_server(hass)
        options = await hass.async_add_executor_job(
            server.create_initialization_options  # Reads package for version info
        )
        protocol_version = (
            request.headers.get(MCP_PROTOCOL_VERSION_HEADER)
            or DEFAULT_NEGOTIATED_VERSION
        )

        async with create_streams() as streams:
            dispatcher: JSONRPCDispatcher[TransportContext] = JSONRPCDispatcher(
                streams.read_stream,
                streams.write_stream,
                inline_methods=frozenset({"initialize"}),
                transport_builder=lambda _metadata: TransportContext(
                    kind="streamable-http",
                    can_send_request=False,
                ),
            )
            connection = Connection.from_envelope(protocol_version, None, None)

            async def run_server() -> None:
                """Run the single-request MCP connection."""
                async with server.lifespan(server) as lifespan_state:
                    await serve_connection(
                        server,
                        dispatcher,
                        connection=connection,
                        lifespan_state=lifespan_state,
                        init_options=options,
                    )

            async with (
                asyncio.timeout(STREAMABLE_TIMEOUT),
                anyio.create_task_group() as task_group,
            ):
                task_group.start_soon(run_server)
                await streams.read_stream_writer.send(SessionMessage(message))
                session_message = await anext(streams.write_stream_reader)
                task_group.cancel_scope.cancel()

        _LOGGER.debug("Sending Streamable HTTP MCP response: %s", session_message)
        return web.json_response(
            data=session_message.message.model_dump(by_alias=True, exclude_none=True)
        )
