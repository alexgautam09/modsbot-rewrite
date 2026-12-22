import discord
from discord.ext import commands


class Moderation(commands.Cog):
    """Server moderation commands."""

    @commands.command(name="kick", brief="Kicks a member from the server.")
    @commands.guild_only()
    @commands.has_guild_permissions(kick_members=True)
    @commands.bot_has_guild_permissions(kick_members=True)
    async def kick(
        self,
        ctx: commands.Context,
        member: discord.Member,
        *,
        reason: str = "No reason provided",
    ):
        """Usage: -kick @member [reason]"""

        if member.id == ctx.author.id:
            await ctx.send("You cannot kick yourself.")
            return

        if member.id == ctx.guild.owner_id:
            await ctx.send("The server owner cannot be kicked.")
            return

        # Discord's role hierarchy prevents members from kicking peers or
        # members whose highest role is above their own.
        if ctx.author.id != ctx.guild.owner_id and member.top_role >= ctx.author.top_role:
            await ctx.send("You can only kick members with a lower top role than yours.")
            return

        bot_member = ctx.guild.me
        if bot_member is None or member.top_role >= bot_member.top_role:
            await ctx.send("I cannot kick that member because their top role is equal to or higher than mine.")
            return

        await member.kick(
            reason=f"{reason} | Requested by {ctx.author} ({ctx.author.id})"
        )
        await ctx.send(f"Kicked **{member}**. Reason: {reason}")


async def setup(bot):
    await bot.add_cog(Moderation())
