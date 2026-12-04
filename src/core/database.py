"""Database – keeps track of which games have already been claimed.

This file manages the SQLite database (stored as /fgc/data/fgc.db inside Docker).
Every time a game is successfully claimed, a record is saved here so the bot
knows not to try claiming it again on the next run.

The database stores: game title, which store it came from, who claimed it,
any redemption codes, and timestamps.
"""

from datetime import datetime, timezone

from sqlalchemy import String, DateTime, Text, func
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from src.core.config import cfg


# ---------------------------------------------------------------------------
# Engine & session factory
# ---------------------------------------------------------------------------

engine = create_async_engine(cfg.database_url, echo=cfg.debug)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    """Shared declarative base for all models."""


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class ClaimedGame(Base):
    """A single row in the database representing one claimed game.
    
    Each game is uniquely identified by (store + user + game_id).
    If a game already exists in the database, we skip it on the next run.
    """

    __tablename__ = "claimed_games"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    store: Mapped[str] = mapped_column(String(32), index=True, comment="epic, gog, prime, steam")
    user: Mapped[str] = mapped_column(String(128), index=True, comment="Account display name")
    game_id: Mapped[str] = mapped_column(String(256), index=True, comment="Store-specific game identifier")
    title: Mapped[str] = mapped_column(String(512))
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(64), default="unknown", comment="claimed, existed, failed, …")
    code: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="Redemption code (GOG / external)")
    extra: Mapped[str | None] = mapped_column(Text, nullable=True, comment="JSON blob for misc data")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return f"<ClaimedGame store={self.store!r} title={self.title!r} status={self.status!r}>"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def init_db() -> None:
    """Create all tables if they don't exist yet and run user-key migrations."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # User key migration (C2): migrate legacy display names to stable email keys
    try:
        from sqlalchemy import text
        async with async_session() as session:
            if cfg.eg_email:
                await session.execute(
                    text("UPDATE claimed_games SET user = :email WHERE store = 'epic' AND user != :email"),
                    {"email": cfg.eg_email},
                )
            if cfg.pg_email:
                await session.execute(
                    text("UPDATE claimed_games SET user = :email WHERE store = 'prime' AND user != :email"),
                    {"email": cfg.pg_email},
                )
            await session.commit()
    except Exception as e:
        print(f"Warning: user key migration skipped: {e}")


async def get_or_create(
    session: AsyncSession,
    *,
    store: str,
    user: str,
    game_id: str,
    title: str,
    url: str | None = None,
    status: str = "unknown",
    code: str | None = None,
) -> tuple[ClaimedGame, bool]:
    """Return existing row or insert a new one.  Returns ``(obj, created)``."""
    from sqlalchemy import select

    stmt = select(ClaimedGame).where(
        ClaimedGame.store == store,
        ClaimedGame.user == user,
        ClaimedGame.game_id == game_id,
    )
    result = await session.execute(stmt)
    obj = result.scalar_one_or_none()
    if obj is not None:
        return obj, False

    obj = ClaimedGame(
        store=store,
        user=user,
        game_id=game_id,
        title=title,
        url=url,
        status=status,
        code=code,
    )
    session.add(obj)
    await session.flush()
    return obj, True


async def export_legacy_jsons() -> None:
    """Export all claimed games from the SQLite database to legacy JSON files.
    
    This writes epic-games.json, gog.json, and prime-gaming.json in the
    original lowdb-like format:
    {
      "data": {
        "user_email": {
          "game_id": {
            "title": "...",
            "time": "...",
            "url": "...",
            "status": "...",
            "store": "...",
            "code": "..." (optional)
          }
        }
      }
    }
    """
    import json
    from pathlib import Path
    from sqlalchemy import select
    from src.core.database import async_session, ClaimedGame
    from src.core.config import cfg
    
    # Map database stores to legacy JSON file names and default display names
    store_configs = {
        "epic": {
            "file": "epic-games.json",
            "display_name": "Epic Games"
        },
        "gog": {
            "file": "gog.json",
            "display_name": "GOG"
        },
        "prime": {
            "file": "prime-gaming.json",
            "display_name": "Prime Gaming"
        },
        "steam": {
            "file": "steam-games.json",
            "display_name": "Steam"
        }
    }
    
    async with async_session() as session:
        stmt = select(ClaimedGame)
        result = await session.execute(stmt)
        games = result.scalars().all()
        
    # Group games by store
    grouped_by_store = {}
    for g in games:
        store_key = g.store
        if store_key not in grouped_by_store:
            grouped_by_store[store_key] = []
        grouped_by_store[store_key].append(g)
        
    for store_key, config in store_configs.items():
        store_games = grouped_by_store.get(store_key, [])
        
        # Build structure: { "data": { "user": { "game_id": { ... } } } }
        data = {}
        for g in store_games:
            usr = g.user or "unknown"
            if usr not in data:
                data[usr] = {}
                
            # Determine the display store name (for prime external stores)
            display_store = config["display_name"]
            if store_key == "prime" and g.extra:
                try:
                    extra_data = json.loads(g.extra)
                    ext_store = extra_data.get("external_store")
                    if ext_store:
                        # Clean up / capitalize (e.g. gog -> GOG, legacy games -> Legacy Games)
                        if ext_store.lower() == "gog":
                            display_store = "GOG"
                        elif ext_store.lower() == "legacy" or ext_store.lower() == "legacy games":
                            display_store = "Legacy Games"
                        else:
                            display_store = ext_store.title()
                except Exception:
                    pass
            
            # Use game_id or fallback to title slug
            game_id = g.game_id or g.title
            
            game_entry = {
                "title": g.title,
                "time": g.created_at.isoformat() if g.created_at else datetime.now(timezone.utc).isoformat(),
                "url": g.url,
                "status": g.status,
                "store": display_store
            }
            if g.code:
                game_entry["code"] = g.code
                
            data[usr][game_id] = game_entry
            
        out = {"data": data}
        
        out_file = Path(cfg._data_dir) / config["file"]
        try:
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump(out, f, indent=4, ensure_ascii=False)
        except Exception as e:
            # We don't want to crash everything if one JSON fails to write
            print(f"Failed to export legacy JSON {config['file']}: {e}")

