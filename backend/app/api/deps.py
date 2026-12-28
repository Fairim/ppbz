"""Общие объекты приложения: создаются один раз при старте."""

from dataclasses import dataclass

from app.config import Settings
from app.email_auth import EmailAuth
from app.user_auth import UserAuth
from app.fio_identity import FioIdentityVerifier
from app.rag.agent import Agent
from app.rag.catalog import Catalog
from app.rag.index import ChunkIndex
from app.rag.retriever import Retriever
from app.rag.tools import ToolExecutor


@dataclass
class AppState:
    settings: Settings
    index: ChunkIndex
    catalog: Catalog
    retriever: Retriever
    agent: Agent
    fio_identity: FioIdentityVerifier
    email_auth: EmailAuth
    user_auth: UserAuth

    @classmethod
    def create(cls, settings: Settings) -> "AppState":
        fio_identity = FioIdentityVerifier(settings)
        user_auth = UserAuth(settings)
        if settings.admin_password:
            user_auth.bootstrap_admin(settings.admin_username, settings.admin_password.get_secret_value())
        index = ChunkIndex(settings)
        catalog = Catalog(settings.meta_dir)
        retriever = Retriever(settings, index)

        def executor() -> ToolExecutor:
            return ToolExecutor(retriever, index, catalog, settings.agent_context_chars)

        return cls(settings, index, catalog, retriever, Agent(settings, executor), fio_identity, EmailAuth(settings), user_auth)
