"""Isolated PostgreSQL + HTTP smoke runtime with all external dispatch disabled."""

from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

from PIL import Image


def sample_image() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (128, 128), "blue").save(stream, format="PNG")
    return stream.getvalue()


def client_request(client, _base_url, method, path, payload=None):
    response = client.request(method, path, json=payload) if payload is not None else client.request(method, path)
    body = response.json() if "json" in response.headers.get("content-type", "") else None
    return response.status_code, body, response.content


@contextmanager
def isolated_runtime():
    """Create and remove only a random smoke_* schema, never the application's tables."""
    import dramatiq
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.api import main, route_support
    from app.api.dependencies import current_user_id
    from app.db import session as db_session
    from app.db.models import Base, ProductRecord
    from app.pipeline.context import ServiceOptions, context_from_product
    from app.settings import get_settings
    from app.worker import actors, dispatch

    original_settings = get_settings()
    schema = f"smoke_{uuid4().hex}"
    admin = create_engine(original_settings.database_url, connect_args={"connect_timeout": 5})
    isolated = None
    created = False
    try:
        with admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        created = True
        isolated = create_engine(
            original_settings.database_url,
            connect_args={"options": f"-csearch_path={schema}", "connect_timeout": 5},
        )
        Base.metadata.create_all(isolated)
        sessions = sessionmaker(bind=isolated, expire_on_commit=False)
        with TemporaryDirectory(prefix="crawler-smoke-") as directory, ExitStack() as stack:
            settings = original_settings.model_copy(update={
                "storage_root": Path(directory), "app_env": "development",
            })
            # Existing modules retain imported get_settings references; new imports use app.settings.
            for name, module in list(sys.modules.items()):
                if name.startswith("app.") and getattr(module, "get_settings", None) is get_settings:
                    stack.enter_context(patch.object(module, "get_settings", return_value=settings))
            stack.enter_context(patch.object(db_session, "engine", isolated))
            for module in (db_session, actors, dispatch):
                stack.enter_context(patch.object(module, "SessionLocal", sessions))
            stack.enter_context(patch("app.config.load_dotenv", return_value={}))
            stack.enter_context(patch("app.http_client.urlopen", side_effect=AssertionError("External HTTP disabled in offline smoke")))
            stack.enter_context(patch.object(actors, "_claim_recovery_tick", return_value=False))
            seen = set()
            for actor in vars(actors).values():
                if isinstance(actor, dramatiq.Actor) and id(actor) not in seen:
                    seen.add(id(actor))
                    stack.enter_context(patch.object(actor, "send"))
                    stack.enter_context(patch.object(actor, "send_with_options"))

            def offline_context(*args, **kwargs):
                kwargs["options"] = ServiceOptions(offline=True)
                return context_from_product(*args, **kwargs)

            stack.enter_context(patch.object(actors, "context_from_product", side_effect=offline_context))
            stack.enter_context(patch.object(route_support, "context_from_product", side_effect=offline_context))

            def get_db():
                with sessions() as session:
                    yield session

            previous = dict(main.app.dependency_overrides)
            main.app.dependency_overrides[db_session.get_db] = get_db
            main.app.dependency_overrides[current_user_id] = lambda: "smoke-test"
            try:
                with TestClient(main.app) as client:
                    def drain(product_id):
                        with sessions() as session:
                            product = session.get(ProductRecord, UUID(product_id))
                            token = product.dispatch_token if product else None
                        if not token:
                            raise AssertionError("Missing durable worker dispatch token")
                        actors.run_product.fn(product_id, token)

                    yield client, drain
            finally:
                main.app.dependency_overrides.clear()
                main.app.dependency_overrides.update(previous)
    finally:
        if isolated is not None:
            isolated.dispose()
        if created:
            # schema is generated above, never supplied by a caller.
            with admin.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()
