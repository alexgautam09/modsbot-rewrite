import contextlib
import io
import random
import asyncio
import os
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote

from matplotlib.font_manager import FontProperties
from matplotlib.mathtext import math_to_image

import aiohttp
import discord

from cogs import config as cfg
from cogs import settings

POTD_RANGE = "POTD!A2:S"
CURATOR_RANGE = "Curators!A3:E"


def is_pc(ctx):
    if ctx.guild is None:
        return False
    return cfg.Config.config["problem_curator_role"] in [
        x.id for x in ctx.author.roles
    ] or cfg.Config.config["mod_role"] in [x.id for x in ctx.author.roles]


async def dm_or_channel(
    user: discord.User, channel: discord.abc.Messageable, content="", *args, **kargs
):
    try:
        if user is not None and not user.bot:
            await user.send(*args, content=content, **kargs)
    except Exception:
        await channel.send(*args, content=user.mention + "\n" + content, **kargs)


def curator_id(curators, value):
    value = str(value)
    if not value:
        return None
    for i in curators:
        for j in range(min(len(i), 4)):
            if value == str(i[j]):
                return i[0]
    return None


def generate_source(potd_row, display=True, caller_id=0):
    """Build a POTD source embed without making optional metadata fatal."""
    def cell(index):
        if index >= len(potd_row) or potd_row[index] is None:
            return ""
        return str(potd_row[index]).strip()

    problem_id = cell(0) or "unknown"
    source_text = cell(4)
    genre = cell(5)
    difficulty = cell(6)

    # Curator details are helpful but must not prevent the source embed from
    # being returned if the Curators worksheet is temporarily unavailable.
    try:
        curators = (
            cfg.Config.service.spreadsheets()
            .values()
            .get(spreadsheetId=cfg.Config.config["potd_sheet"], range=CURATOR_RANGE)
            .execute()
            .get("values", [])
        )
        potd_curator_id = curator_id(curators, cell(3))
    except Exception:
        potd_curator_id = None

    curator = (
        "Unknown Curator"
        if potd_curator_id is None
        else f"<@!{potd_curator_id}>"
    )

    has_hint = "✅" if cell(9) else "❌"
    has_answer = "✅" if cell(12) else "❌"
    has_solution = "✅" if (cell(14) or cell(15)) else "❌"

    source = discord.Embed()
    source.add_field(name="Curator", value=curator)

    if display:
        if source_text:
            padding = " " * max(35 - len(source_text), 1)
            source.add_field(
                name="Source",
                value=f"||{chr(96)}{source_text}{padding}{chr(96)}||",
            )
        else:
            source.add_field(name="Source", value="(Not provided)")
        source.add_field(
            name="Difficulty",
            value=f"||{chr(96)}{difficulty.ljust(5)}{chr(96)}||"
            if difficulty else "(Not provided)",
        )
        source.add_field(
            name="Genre",
            value=f"||{chr(96)}{genre.ljust(5)}{chr(96)}||"
            if genre else "(Not provided)",
        )
    else:
        source.add_field(name="Source", value="(To be revealed)")
        source.add_field(name="Difficulty", value="(To be revealed)")
        source.add_field(name="Genre", value="(To be revealed)")

    source.add_field(name="Hint", value=has_hint)
    source.add_field(name="Answer", value=has_answer)
    source.add_field(name="Solution", value=has_solution)

    # Ratings are optional metadata. A missing or out-of-date ratings table
    # should never stop the main source information from being sent.
    community_rating = ""
    try:
        cursor = cfg.db.cursor()
        cursor.execute(
            """
            SELECT blacklisted_user_id
            FROM potd_rater_blacklist
            WHERE discord_user_id = ?
            LIMIT 1000000
            """,
            (str(caller_id),),
        )
        blacklisted_users = [str(row[0]) for row in cursor.fetchall()]

        if blacklisted_users:
            placeholders = ",".join("?" for _ in blacklisted_users)
            cursor.execute(
                "SELECT * FROM ratings WHERE prob = ? "
                f"AND userid NOT IN ({placeholders})",
                (problem_id, *blacklisted_users),
            )
        else:
            cursor.execute(
                "SELECT * FROM ratings WHERE prob = ?",
                (problem_id,),
            )
        result = cursor.fetchall()

        if result:
            community_rating = (
                f"There are {len(result)} community difficulty ratings. "
            )
            if display and difficulty:
                with contextlib.suppress(Exception):
                    underrate_count = sum(
                        row[3] < int(difficulty) for row in result
                    )
                    overrate_count = sum(
                        row[3] > int(difficulty) for row in result
                    )
                    if underrate_count:
                        community_rating += (
                            f"{underrate_count} rated lower than current rating. "
                        )
                    if overrate_count:
                        community_rating += (
                            f"{overrate_count} rated higher than current rating. "
                        )
            community_rating += "\n"
    except Exception:
        community_rating = ""

    footer = (
        f"{community_rating}Use -rating {problem_id} to check the community "
        f"difficulty rating of this problem or -rate {problem_id} rating to rate "
        "it yourself. React with a 👍 if you liked the problem. "
    )
    source.set_footer(text=footer)
    return source

async def edit_source(bot, potd):
    sheet = get_potd_sheet()
    potd_row = get_potd_row(potd, sheet)
    with contextlib.suppress(Exception):
        potd_source = (
            generate_source(potd_row, True)
            if datetime.now() - timedelta(hours=10) - timedelta(days=1)
            > datetime.strptime(
                potd_row[cfg.Config.config["potd_sheet_date_col"]], "%d %b %Y"
            )
            else generate_source(potd_row, False)
        )
        potd_source_msg_id = potd_row[cfg.Config.config["potd_sheet_message_id_col"]]
        potd_source_msg = await bot.get_channel(
            cfg.Config.config["potd_channel"]
        ).fetch_message(potd_source_msg_id)
        await potd_source_msg.edit(embed=potd_source)


async def fetch(ctx, number: int, flag: str = ""):
    # Google Sheets access is synchronous; avoid blocking every Discord command.
    potd_row = await asyncio.to_thread(
        lambda: get_potd_row(number, get_potd_sheet())
    )

    if potd_row is None:
        await ctx.send(f"There is no potd for day {number}. ")
        return
    else:
        # Create the message to send
        try:
            # if there is image link, just send it out
            image_link = check_for_image_link(potd_row)
            if image_link and "t" not in flag:
                async with aiohttp.ClientSession() as session:
                    async with session.get(image_link) as resp:
                        if resp.status != 200:
                            return await ctx.send("Could not download file...")
                        data = io.BytesIO(await resp.read())
                        if "s" not in flag:
                            await ctx.send(file=discord.File(data, f"potd{number}.png"))
                        else:
                            await ctx.send(
                                file=discord.File(data, f"SPOILER_potd{number}.png")
                            )
            # if no image link, send tex
            else:
                if "s" not in flag and flag.isdigit():
                    await ctx.send("Did you mean ``-search``?")
                    return
                output = await texify_potd(ctx, potd_row)
                await send_latex(
                    ctx,
                    output,
                    spoiler="s" in flag,
                    delete_after=10,
                    filename=f"potd{number}.png",
                )
        except IndexError:
            await ctx.send(f"There is no potd for day {number}. ")
            return


def check_for_image_link(potd_row) -> Optional[str]:
    if len(potd_row) >= 19 and potd_row[
        cfg.Config.config["potd_sheet_image_link_col"]
    ] not in [None, ""]:
        return potd_row[cfg.Config.config["potd_sheet_image_link_col"]]
    else:
        return None



_MATH_TOKEN = re.compile(
    r"(\$\$.*?\$\$|\\\[.*?\\\]|\$.*?\$|\\\(.*?\\\)|"
    r"\\begin\{(?:align\*?|equation\*?|gather\*?|gathered|aligned|"
    r"multline\*?|cases|matrix|pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix)\}"
    r".*?\\end\{(?:align\*?|equation\*?|gather\*?|gathered|aligned|"
    r"multline\*?|cases|matrix|pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix)\})",
    re.DOTALL,
)


def _latex_text(text: str) -> str:
    """Convert a prose fragment into safe LaTeX text-mode content."""
    text = re.sub(
        r"\\(?:text|textbf|textit|emph|textrm|textnormal|texttt|underline|textsc|mbox)"
        r"\s*\{([^{}]*)\}",
        r"\1",
        text,
    )
    text = re.sub(r"\\url\s*\{([^{}]*)\}", r"\1", text)
    text = text.replace(r"\&", "&").replace(r"\_", "_")
    text = text.replace(r"\%", "%").replace(r"\#", "#")
    leading_space = bool(text[:1].isspace())
    trailing_space = bool(text[-1:].isspace())
    text = text.strip()
    replacements = {
        "\\": r"\backslash ",
        "{": r"\{",
        "}": r"\}",
        "#": r"\#",
        "$": r"\$",
        "%": r"\%",
        "&": r"\&",
        "_": r"\_",
        "^": r"\^{}",
    }
    escaped = "".join(replacements.get(char, char) for char in text)
    if not escaped:
        return r"\ " if leading_space or trailing_space else ""
    return (
        (r"\ " if leading_space else "")
        + rf"\text{{{escaped}}}"
        + (r"\ " if trailing_space else "")
    )


def _latex_expression(source: str) -> str:
    """Turn a problem's LaTeX body into one fxTeX-compatible math expression."""
    fence = chr(96) * 3
    source = source.strip()
    if source.startswith(fence):
        source = source.split("\n", 1)[-1]
    if source.endswith(fence):
        source = source[:-len(fence)]
    source = re.sub(r"<@!?\d+>", "", source)
    source = re.sub(r"\\vspace\*?\s*\{[^{}]*\}", "", source)
    source = re.sub(
        r"\\setlength\s*(?:\{\\(?:parindent|parskip)\}|\\(?:parindent|parskip))"
        r"\s*\{[^{}]*\}",
        "",
        source,
    )
    source = re.sub(
        r"\\(?:noindent|smallskip|medskip|bigskip|newpage|clearpage|par)\b",
        "",
        source,
    )
    source = re.sub(
        r"\\begin\{(?:itemize|enumerate|description|center|flushleft|flushright)\}"
        r"|\\end\{(?:itemize|enumerate|description|center|flushleft|flushright)\}",
        "\n",
        source,
    )
    source = re.sub(r"\\item\b", "\n", source)
    source = source.replace(r"\begin{align*}", r"\begin{aligned}")
    source = source.replace(r"\end{align*}", r"\end{aligned}")
    source = source.replace(r"\begin{align}", r"\begin{aligned}")
    source = source.replace(r"\end{align}", r"\end{aligned}")
    rows = [[]]
    for part in _MATH_TOKEN.split(source):
        if not part:
            continue
        is_math = (
            (part.startswith("$$") and part.endswith("$$"))
            or (part.startswith(r"\[") and part.endswith(r"\]"))
            or (part.startswith("$") and part.endswith("$"))
            or (part.startswith(r"\(") and part.endswith(r"\)"))
            or part.startswith(r"\begin{")
        )
        if is_math:
            if part.startswith("$$"):
                formula = part[2:-2]
                if rows[-1]:
                    rows.append([])
                rows[-1].append(r"\displaystyle " + formula.strip())
                rows.append([])
            elif part.startswith(r"\["):
                formula = part[2:-2]
                if rows[-1]:
                    rows.append([])
                rows[-1].append(r"\displaystyle " + formula.strip())
                rows.append([])
            elif part.startswith(r"\begin{"):
                if rows[-1]:
                    rows.append([])
                rows[-1].append(part.strip())
                rows.append([])
            elif part.startswith("$"):
                rows[-1].append(part[1:-1].strip())
            else:
                rows[-1].append(part[2:-2].strip())
            continue

        text_lines = re.split(r"\\\\|\r?\n", part)
        for index, line in enumerate(text_lines):
            converted = _latex_text(line)
            if converted:
                rows[-1].append(converted)
            if index != len(text_lines) - 1:
                rows.append([])

    rendered_rows = [" ".join(item for item in row if item) for row in rows]
    rendered_rows = [row for row in rendered_rows if row]
    if not rendered_rows:
        return ""
    if len(rendered_rows) == 1:
        return rendered_rows[0]
    return r"\begin{gathered}" + r"\\[6pt]".join(rendered_rows) + r"\end{gathered}"


def _render_local_mathtext(source: str) -> Optional[bytes]:
    """Render common LaTeX math locally, without an API key or network access."""
    expression = _latex_expression(source)
    if not expression:
        return None

    # Matplotlib's mathtext supports common olympiad notation but not full TeX.
    expression = re.sub(r"\\displaystyle\b", "", expression)
    expression = re.sub(r"\\begin\{gathered\}|\\end\{gathered\}", "", expression)
    expression = expression.replace(r"\\[6pt]", r"\\")
    if r"\begin{" in expression or r"\end{" in expression or r"\\" in expression:
        return None

    output = io.BytesIO()
    try:
        math_to_image(
            "$" + expression + "$",
            output,
            prop=FontProperties(size=22),
            dpi=180,
            format="png",
            color="#111111",
        )
        data = output.getvalue()
        return data if data.startswith(b"\x89PNG\r\n\x1a\n") else None
    except (ValueError, RuntimeError, TypeError):
        return None


async def render_latex_png(source: str) -> Optional[bytes]:
    """Render a LaTeX problem/hint to PNG through the fxTeX service."""
    expression = _latex_expression(source)
    if not expression:
        return None

    # Prefer local MathText for common expressions: it is immediate, needs no
    # API key, and avoids making a network request for ordinary fractions.
    try:
        local_image = await asyncio.to_thread(_render_local_mathtext, source)
        if local_image is not None:
            return local_image
    except Exception:
        pass

    try:
        # fxTeX (the current CodeCogs renderer) returns PNG bytes directly.
        # Encode the entire equation: bare '+' and '&' have special URL meanings.
        equation = r"\dpi{180}\bg{ffffff}\fg{111111}" + expression
        url = "https://fxtex.codecogs.com/png.image?" + quote(equation, safe="")
        headers = {"User-Agent": "ModsBot-LaTeX-Renderer/1.0"}
        api_key = os.getenv("FXTEX_API_KEY")
        if api_key:
            headers["X-API-Key"] = api_key

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as response:
                if response.status == 200:
                    content = await response.read()
                    if content.startswith(b"\x89PNG\r\n\x1a\n"):
                        return content
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass

    # CodeCogs expects an app key for server-side clients. Keep basic math
    # usable in Codespaces even when FXTEX_API_KEY has not been configured.
    try:
        return await asyncio.to_thread(_render_local_mathtext, source)
    except Exception:
        return None


async def send_latex(
    ctx,
    latex: str,
    *,
    spoiler: bool = False,
    delete_after: Optional[float] = None,
    filename: str = "rendered-math.png",
):
    """Send rendered LaTeX, falling back to a code block if rendering is unavailable."""
    image = await render_latex_png(latex)
    if image is not None:
        if spoiler and not filename.startswith("SPOILER_"):
            filename = "SPOILER_" + filename
        return await ctx.send(
            file=discord.File(io.BytesIO(image), filename=filename),
            delete_after=delete_after,
        )
    fence = chr(96) * 3
    fallback = f"||{fence}latex\n{latex}\n{fence}||" if spoiler else f"{fence}latex\n{latex}\n{fence}"
    return await ctx.send(fallback, delete_after=delete_after)


async def texify_potd(ctx, potd_row) -> str:
    if ctx is None:
        indents = cfg.Config.config.get("indents", ["on"])[0]
    else:
        indents = await settings.get_setting(ctx, "indents")
    return (
        "```tex\n\\textbf{Day "
        + str(potd_row[cfg.Config.config["potd_sheet_id_col"]])
        + "} --- "
        + str(potd_row[cfg.Config.config["potd_sheet_day_col"]])
        + " "
        + str(potd_row[cfg.Config.config["potd_sheet_date_col"]])
        + "\\vspace{11pt}\\\\"
        + (
            "\\setlength\\parindent{1.5em}"
            if indents == "on"
            # from https://web.evanchen.cc/faq-latex.html#L-18
            else "\\setlength{\\parskip}{1.3ex}\\setlength{\\parindent}{0pt}"
        )
        + str(potd_row[cfg.Config.config["potd_sheet_statement_col"]])
        + "```"
    )


def pick_potd(
    diff_lower_bound_filter,
    diff_upper_bound_filter,
    genre_filter,
    potds,
    already_picked,
    ctx,
    search_unsolved: bool,
    tag_filter="",
):
    solved_potd = []
    if search_unsolved:
        get_solved_potd = get_potd_solved(ctx)
        get_read_potd = get_potd_read(ctx)
        solved_potd = get_solved_potd + get_read_potd

    def match_genre(x, genre_filter):
        if len(genre_filter) == 0:
            return True

        # Special Case: When user searching for "G", it will reject C
        if genre_filter == {"G"}:
            genres = set(x[cfg.Config.config["potd_sheet_genre_col"]])
            return "G" in genres and "C" not in genres

        for genre in genre_filter:
            if len(
                set(x[cfg.Config.config["potd_sheet_genre_col"]]).intersection(genre)
            ) == len(genre):
                return True
        return False

    def match_tag(x, tag_filter):
        if tag_filter == "":
            return True
        tags = [y.strip() for y in tag_filter.upper().split(",")]
        tags_in_problem = [
            y.strip()
            for y in x[cfg.Config.config["potd_sheet_tags_col"]].upper().split(",")
        ]
        for tag in tags:
            if tag not in tags_in_problem:
                return False
        return True

    today = datetime.strptime(datetime.now().strftime("%d %b %Y"), "%d %b %Y")

    # filter by genre and difficulty
    if type(diff_upper_bound_filter) is int:
        filtered_potds = [
            x
            for x in potds
            if len(x)
            > max(
                cfg.Config.config["potd_sheet_difficulty_col"],
                cfg.Config.config["potd_sheet_genre_col"],
            )
            and x[cfg.Config.config["potd_sheet_difficulty_col"]].isnumeric()
            and int(x[cfg.Config.config["potd_sheet_difficulty_col"]])
            >= diff_lower_bound_filter
            and int(x[cfg.Config.config["potd_sheet_difficulty_col"]])
            <= diff_upper_bound_filter
            and match_genre(x, genre_filter)
            and match_tag(x, tag_filter)
            and datetime.strptime(
                x[cfg.Config.config["potd_sheet_date_col"]], "%d %b %Y"
            )
            < today
        ]
    else:  # if diff bound is "T"
        filtered_potds = [
            x
            for x in potds
            if len(x)
            > max(
                cfg.Config.config["potd_sheet_difficulty_col"],
                cfg.Config.config["potd_sheet_genre_col"],
            )
            and (
                (
                    x[cfg.Config.config["potd_sheet_difficulty_col"]].isnumeric()
                    and int(x[cfg.Config.config["potd_sheet_difficulty_col"]])
                    >= diff_lower_bound_filter
                )
                or not x[cfg.Config.config["potd_sheet_difficulty_col"]].isnumeric()
            )
            and match_genre(x, genre_filter)
            and match_tag(x, tag_filter)
            and datetime.strptime(
                x[cfg.Config.config["potd_sheet_date_col"]], "%d %b %Y"
            )
            < today
        ]

    # pick a POTD
    if filtered_potds:
        filtered_potds_id = list(
            map(
                lambda x: int(x[cfg.Config.config["potd_sheet_id_col"]]),
                filtered_potds,
            )
        )
        unsolved_potds_id = [
            x
            for x in filtered_potds_id
            if x not in solved_potd
            if x not in already_picked
        ]
        if unsolved_potds_id:
            picked_potd = int(random.choice(unsolved_potds_id))
        else:
            not_repeated_potds_id = [
                x for x in filtered_potds_id if x not in already_picked
            ]
            if not_repeated_potds_id:
                picked_potd = int(random.choice(not_repeated_potds_id))
            else:
                picked_potd = int(random.choice(filtered_potds_id))
        return picked_potd
    else:
        return None


def get_potd_statement(number: int, potds):
    current_potd = int(
        potds[0][0]
    )  # this will be the top left cell which indicates the latest added potd

    if number > current_potd:
        return None

    potd_row = potds[current_potd - number]  # this gets the row requested

    # Create the tex
    try:
        return potd_row[cfg.Config.config["potd_sheet_statement_col"]]
    except IndexError:
        return None


def get_potd_solved(ctx):
    cursor = cfg.db.cursor()
    cursor.execute(
        "SELECT discord_user_id, potd_id, create_date FROM potd_solves "
        f"WHERE discord_user_id = {ctx.author.id} "
        "ORDER BY potd_id DESC"
    )
    return [x[1] for x in cursor.fetchall()]


def get_potd_read(ctx):
    cursor = cfg.db.cursor()
    cursor.execute(
        "SELECT discord_user_id, potd_id, create_date FROM potd_read "
        f"WHERE discord_user_id = {ctx.author.id} "
        "ORDER BY potd_id DESC"
    )
    return [x[1] for x in cursor.fetchall()]


def get_potd_todo(ctx):
    cursor = cfg.db.cursor()
    cursor.execute(
        "SELECT discord_user_id, potd_id, create_date FROM potd_todo "
        f"WHERE discord_user_id = {ctx.author.id} "
        "ORDER BY potd_id DESC"
    )
    return [x[1] for x in cursor.fetchall()]


def get_potd_rated(ctx):
    cursor = cfg.db.cursor()
    cursor.execute(f"SELECT * FROM ratings WHERE userid = {ctx.author.id}")
    return [x[1] for x in cursor.fetchall()]


def get_potd_sheet():
    return (
        cfg.Config.service.spreadsheets()
        .values()
        .get(spreadsheetId=cfg.Config.config["potd_sheet"], range=POTD_RANGE)
        .execute()
    )


def get_potd_row(number, sheet):
    """Return the spreadsheet row for a POTD number, or None if it is unavailable."""
    try:
        number = int(number)
        values = sheet.get("values", [])
        if not values or not values[0] or values[0][0] in (None, ""):
            return None
        current_potd = int(values[0][0])
    except (AttributeError, IndexError, TypeError, ValueError):
        return None

    if number < 1 or number > current_potd:
        return None

    row_index = current_potd - number
    if row_index < 0 or row_index >= len(values):
        return None

    row = values[row_index]
    return row if row else None
