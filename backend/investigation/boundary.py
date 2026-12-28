"""ASGI boundary before JSON parsing; protects every route, including reads and docs."""
import asyncio
import anyio
from starlette.responses import JSONResponse

from . import controls
from .video_transcribe import max_video_bytes

VIDEO_ROUTE_PATH = '/api/investigations/video'
VIDEO_MULTIPART_OVERHEAD_BYTES = 64 * 1024
VIDEO_REQUEST_TIMEOUT_SECONDS = 180


class WorkspaceBoundary:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        is_video_upload = (
            scope.get('method') == 'POST'
            and scope.get('path', '').rstrip('/') == VIDEO_ROUTE_PATH
        )
        lease = None
        response_started = False

        async def tracked_send(message):
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            controls.authorize_scope(scope)
            lease_duration = VIDEO_REQUEST_TIMEOUT_SECONDS + 30 if is_video_upload else 120
            lease, limits = await anyio.to_thread.run_sync(controls.admit_request, lease_duration)
            headers = dict(scope.get('headers', []))
            try:
                length = int(headers.get(b'content-length', b'0'))
                if length < 0:
                    raise ValueError
            except ValueError:
                raise controls.LimitExceeded('Invalid Content-Length.', 400) from None

            if is_video_upload:
                try:
                    media_limit = max_video_bytes()
                except ValueError as exc:
                    raise controls.LimitExceeded(str(exc), 500) from None
                envelope_limit = media_limit + VIDEO_MULTIPART_OVERHEAD_BYTES
                if length > envelope_limit:
                    mb_display = media_limit / (1024 * 1024)
                    raise controls.LimitExceeded(
                        f'Uploaded media exceeds the {mb_display:g} MB file size limit.',
                        413,
                    )
                received = 0

                async def streaming_receive():
                    nonlocal received
                    message = await receive()
                    if message['type'] == 'http.disconnect':
                        raise controls.LimitExceeded('Request interrupted.', 400)
                    chunk = message.get('body', b'')
                    received += len(chunk)
                    if received > envelope_limit:
                        mb_display = media_limit / (1024 * 1024)
                        raise controls.LimitExceeded(
                            f'Uploaded media exceeds the {mb_display:g} MB file size limit.',
                            413,
                        )
                    return message

                await asyncio.wait_for(
                    self.app(scope, streaming_receive, tracked_send),
                    VIDEO_REQUEST_TIMEOUT_SECONDS,
                )
            else:
                if length > limits['request_bytes']:
                    raise controls.LimitExceeded('Request body exceeds the workspace byte limit.', 413)

                async def read_body():
                    body = bytearray()
                    while True:
                        message = await receive()
                        if message['type'] == 'http.disconnect':
                            raise controls.LimitExceeded('Request interrupted.', 400)
                        chunk = message.get('body', b'')
                        if len(body) + len(chunk) > limits['request_bytes']:
                            raise controls.LimitExceeded('Request body exceeds the workspace byte limit.', 413)
                        body.extend(chunk)
                        if not message.get('more_body', False):
                            return bytes(body)

                try:
                    body = await asyncio.wait_for(read_body(), 15)
                except asyncio.TimeoutError:
                    raise controls.LimitExceeded('Request body timed out.', 408) from None
                delivered = False

                async def buffered_receive():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {'type': 'http.request', 'body': body, 'more_body': False}
                    return await receive()

                # Deadlines bound the request lease; network fetches also have their own bounds.
                await asyncio.wait_for(self.app(scope, buffered_receive, tracked_send), 60)
        except controls.LimitExceeded as exc:
            await JSONResponse(
                {'detail': str(exc)},
                status_code=exc.status,
                headers={'Retry-After': '60'} if exc.status == 429 else {},
            )(scope, receive, send)
        except asyncio.TimeoutError:
            if response_started:
                raise
            await JSONResponse({'detail': 'Workspace request timed out.'}, status_code=504)(scope, receive, send)
        finally:
            if lease:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(controls.release_request, lease)
