import os
import sqlite3
from datetime import datetime, timezone

import bidict
from apiclient import discovery
from discord.ext import commands
from google.oauth2 import service_account
from ruamel.yaml import YAML

Cog = commands.Cog
db = sqlite3.connect("data/modsdb.db")


def is_staff(ctx):
    config = Config.config or {}
    return False if ctx.guild is None else ctx.author.id in config.get("staff", set())


def is_mod_or_tech(ctx):
    config = Config.config or {}
    if ctx.guild is None or ctx.guild.id != config.get("mods_guild"):
        return False
    roles = {role.id for role in ctx.author.roles}
    return config.get("mod_role") in roles or config.get("tech_role") in roles


def is_contest_chair(ctx):
    config = Config.config or {}
    if ctx.guild is None or ctx.guild.id != config.get("mods_guild"):
        return False
    roles = {role.id for role in ctx.author.roles}
    return config.get("mod_role") in roles or config.get("contest_chair_role") in roles


def is_active(ctx):
    config = Config.config or {}
    if ctx.guild is None or ctx.guild.id != config.get("mods_guild"):
        return False
    roles = {role.id for role in ctx.author.roles}
    return config.get("active_role") in roles


def timestamp(dt: datetime):
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return int((dt - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds())


class Config(Cog):
    config = None
    service = None

    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    secret_file = os.path.join(os.getcwd(), "config/credentials.json")

    def __init__(self, bot):
        yaml = YAML(typ="safe", pure=True)
        with open("config/config.yml", encoding="utf-8") as f:
            main_config = yaml.load(f) or {}

        local_path = "config/config.local.yml"
        if os.path.exists(local_path):
            with open(local_path, encoding="utf-8") as f:
                local_config = yaml.load(f) or {}
            main_config.update(local_config)
            print("[Config] Loaded local config")

        # Publish config before any optional external API calls. Other cogs
        # import this module while loading, so this must never remain None.
        Config.config = main_config
        Config.config.setdefault("staff", set())
        Config.config["pc_codes"] = bidict.bidict()
        self.bot = bot

        try:
            credentials = service_account.Credentials.from_service_account_file(
                self.secret_file, scopes=self.scopes
            )
            Config.service = discovery.build(
                "sheets", "v4", credentials=credentials, cache_discovery=False
            )
            rows = (
                Config.service.spreadsheets()
                .values()
                .get(
                    spreadsheetId=Config.config["potd_sheet"],
                    range="'Curators'!A3:E1000",
                )
                .execute()
                .get("values", [])
            )
            for pc in rows:
                if len(pc) >= 3 and pc[0] and pc[2]:
                    Config.config["pc_codes"][int(pc[0])] = pc[2]
            print(f"[Config] Loaded {len(Config.config['pc_codes'])} curator codes")
        except Exception as exc:
            # A Sheets outage or a missing optional tab should not prevent
            # unrelated bot commands/cogs from loading.
            Config.service = None
            print(f"[Config] Google Sheets initialization failed: {exc}")

    @commands.command(
        aliases=["cfl"],
        brief="Gets a config variable from the loaded config.yml file. ",
    )
    async def config_load(self, ctx, name):
        if name not in Config.config:
            await ctx.send("No config with that name found!")
        else:
            await ctx.send(str(Config.config[name]))


async def setup(bot):
    await bot.add_cog(Config(bot))
