from unittest.mock import patch

from app.config import settings
from app.deps import require_admin_token
from app.routers import ingest, storage, titles


def test_admin_token_is_not_required():
    with patch.object(settings, "admin_api_key", None):
        require_admin_token()
    with patch.object(settings, "admin_api_key", "admin-secret"):
        require_admin_token()


def _requires_admin(route) -> bool:
    return any(
        getattr(dep, "call", None) is require_admin_token
        for dep in route.dependant.dependencies
    )


def test_storage_routes_require_admin_token():
    assert storage.router.routes
    for route in storage.router.routes:
        assert _requires_admin(route), route.path


def test_ingest_routes_require_admin_token():
    assert ingest.router.routes
    for route in ingest.router.routes:
        assert _requires_admin(route), route.path


def test_mec_generate_requires_admin_token():
    route = next(r for r in titles.router.routes if r.path.endswith("/mec/generate"))
    assert _requires_admin(route)
