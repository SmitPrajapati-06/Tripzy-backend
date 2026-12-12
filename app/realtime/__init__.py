"""Real-time updates (Phase 7).

``events``   what may be published, and the per-transaction queue
``hub``      connections of *this* process and who receives what
``broker``   carries events to the hub: in-process, or PostgreSQL NOTIFY
``access``   authentication and authorization for sockets
The WebSocket endpoint is ``app/api/v1/routes/realtime.py``.

Events only say *what changed*; clients re-read the normal authorized REST
endpoints. They never carry amounts and are never a source of financial truth.
"""
