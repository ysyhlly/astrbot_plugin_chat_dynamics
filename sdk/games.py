"""Shared, in-process identities only. Wiki source details stay with the Wiki extension."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Game:
    game_id: str
    name: str
    aliases: tuple[str, ...]
    steam_appid: str = ""

    @property
    def label(self) -> str:
        return self.name.partition(" (")[0]


BUILTINS = (
    Game("astral_party", "吉星派对 (Astral Party)",
         ("astral_party", "astral party", "astralparty", "吉星派对", "吉星", "星引擎", "星引擎party", "星引擎派对", "ap"), "2622000"),
    Game("delta_force", "三角洲行动 (Delta Force)",
         ("delta_force", "delta force", "deltaforce", "三角洲行动", "三角洲", "鼠鼠", "烽火地带", "全面战场", "df"), "2507950"),
    Game("duckov", "逃离鸭科夫 (Escape from Duckov)",
         ("鸭科夫", "逃离鸭科夫", "duckov", "escape from duckov", "escape_from_duckov", "鴨科夫", "逃離鴨科夫", "escapefromduckov"), "3167020"),
    Game("valorant", "无畏契约 (VALORANT)",
         ("valorant", "val", "vct", "无畏契约", "瓦", "瓦罗兰特", "瓦学弟"), ""),
    Game("cs", "CS / CS2 (Counter-Strike)",
         ("cs", "cs2", "csgo", "cs:go", "counter-strike", "counter strike", "反恐精英", "counter-strike 2", "counter strike 2"), "730"),
    Game("minecraft", "我的世界 (Minecraft)",
         ("minecraft", "mc", "我的世界", "麦块"), ""),
    Game("arknights", "明日方舟 (Arknights)",
         ("arknights", "ak", "prts", "明日方舟", "方舟", "舟", "舟游"), ""),
    Game("endfield", "明日方舟：终末地 (Arknights: Endfield)",
         ("endfield", "zmd", "arknights endfield", "明日方舟终末地", "明日方舟：终末地", "终末地", "arknights: endfield"), ""),
    Game("slay_the_spire", "杀戮尖塔 (Slay the Spire)",
         ("slay_the_spire", "slay the spire", "sts", "sts1", "杀戮尖塔", "杀戮尖塔1", "尖塔", "尖塔1", "爬塔"), "646570"),
    Game("slay_the_spire_2", "杀戮尖塔 2 (Slay the Spire 2)",
         ("slay_the_spire_2", "slay the spire 2", "slay the spire ii", "sts2", "杀戮尖塔2", "尖塔2", "爬塔2"), "2868840"),
    Game("terraria", "泰拉瑞亚 (Terraria)",
         ("terraria", "tr", "泰拉瑞亚", "泰拉"), "105600"),
)
BY_ID = {g.game_id: g for g in BUILTINS}


def game_fields(game_id: str) -> dict[str, Any]:
    g = BY_ID[game_id]
    return {"game_id": game_id, "name": g.name, "aliases": g.aliases, "steam_appid": g.steam_appid}


def key(value: Any) -> str:
    text = str(value or "").replace("®", "").replace("™", "")
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip("《》")


def appid(value: Any) -> str:
    raw = str(value or "").strip()
    return raw if (0 < len(raw) <= 10 and raw.isascii() and raw.isdigit() and not raw.startswith("0")
                   and int(raw) <= 4294967295) else ""


class GameCatalog:
    """Match whole names. AppIDs and built-in names take precedence over custom aliases."""

    def __init__(self, games: tuple[Game, ...] = BUILTINS) -> None:
        self.by_app: dict[str, Game] = {}
        self.by_name: dict[str, Game] = {}
        identities = {g.game_id: g for g in games}
        # Reserve built-in names before importing custom IDs, aliases and source overrides.
        for base in BUILTINS:
            if game := identities.get(base.game_id):
                self._add(game, base)
        # Reserve proper titles before secondary aliases in older configurations.
        for game in games:
            if title := key(game.name):
                self.by_name.setdefault(title, game)
        for game in games:
            self._add(game, game)

    def _add(self, game: Game, identity: Game) -> None:
        if identity.steam_appid:
            self.by_app.setdefault(identity.steam_appid, game)
        for alias in (identity.game_id, identity.name, identity.label, *identity.aliases):
            if name := key(alias):
                self.by_name.setdefault(name, game)

    def match(self, name: str, steam_id: str = "") -> Game | None:
        identifier = appid(steam_id)
        if identifier and identifier in self.by_app:
            return self.by_app[identifier]
        game = self.by_name.get(key(name))
        return None if identifier and game and game.steam_appid and game.steam_appid != identifier else game


DEFAULT_CATALOG = GameCatalog()
