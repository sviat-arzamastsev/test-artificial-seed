---
name: fastapi_dev
description: HTTP API development with FastAPI/Pydantic - app structure, routing, validation, status codes, error handling.
triggers: fastapi, api, endpoint, endpoints, route, routes, router, rest, http, pydantic, status code, web service
activate_cmd: \buvicorn\b
activate_text: \bfrom fastapi\b|\bimport fastapi\b
---
## Structure
- App factory `create_app(<config>) -> FastAPI`: build the app, attach config to `app.state`,
  include routers, register startup work. No module-level connections or global state, so tests
  can create isolated instances.
- Group endpoints per resource with `APIRouter`; keep request/response models in a schemas module.
- Resources (DB connections, clients) via dependencies with `yield` so they are always closed.

## Validation (Pydantic v2)
- Separate input and output models (`XCreate`, `X`). Put constraints in the model:
  `Field(min_length=1)`, `Field(ge=1, le=5)`, `Literal[...]`. Invalid input then yields 422
  automatically — don't validate by hand.
- v2 API: `model_dump()`, `model_validate()`, `model_config = ConfigDict(...)`.
- `response_model` must match what the handler returns, or responses fail at runtime.

## Status codes & errors
- Create -> `status_code=201`; delete -> `204` with no body; missing resource -> `404` via
  `raise HTTPException(status_code=404, detail=...)`; conflicts -> `409`; bad input -> `422`.
- Check "not found" BEFORE using a lookup result: indexing/attribute access on `None` is a 500.
- Translate expected low-level errors (e.g. DB integrity errors) into 4xx; an unhandled
  exception (500) is always a bug.

## Routing pitfalls
- Routes match in declaration order: a static path (`/items/search`) declared after a
  parameterized one (`/items/{item_id}`) is shadowed and the request fails validation (422).
- Type path/query params (`item_id: int`, `q: str | None = None`).
- Aggregates over empty sets (avg/max of nothing) need an explicit value (`None`/0) per the spec.

## Startup work
Run synchronous setup (e.g. migrations) inside the factory or a `lifespan` handler.
