#!/usr/bin/env python3
"""Generate five original Email-to-Computer logo explorations as standalone SVGs."""

from html import escape
from pathlib import Path
from textwrap import dedent


OUTPUT_DIR = Path(__file__).resolve().parent


def logo_svg(title: str, description: str, background: str, artwork: str) -> str:
    """Wrap vector artwork in a consistent, transparent-outside app-icon canvas."""
    return dedent(
        f"""\
        <svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512" role="img" aria-labelledby="title description">
          <title id="title">{escape(title)}</title>
          <desc id="description">{escape(description)}</desc>
          <rect x="16" y="16" width="480" height="480" rx="112" fill="{background}"/>
          {artwork}
        </svg>
        """
    )


def reply_loop() -> str:
    return logo_svg(
        "Reply Loop",
        "A two-way reply loop surrounds an envelope containing a terminal prompt.",
        "#0F172A",
        """
        <circle cx="256" cy="256" r="190" fill="#111C33"/>
        <path d="M116 246C116 150 190 92 286 100" fill="none" stroke="#60A5FA" stroke-width="20" stroke-linecap="round"/>
        <path d="M300 100L256 78L266 126Z" fill="#60A5FA"/>
        <path d="M396 266C396 362 322 420 226 412" fill="none" stroke="#34D399" stroke-width="20" stroke-linecap="round"/>
        <path d="M212 412L256 390L246 436Z" fill="#34D399"/>
        <rect x="156" y="156" width="200" height="200" rx="42" fill="#F8FAFC"/>
        <path d="M178 182L256 238L334 182" fill="none" stroke="#1D4ED8" stroke-width="14" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M202 274L244 308L202 342" fill="none" stroke="#0F172A" stroke-width="16" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M264 342H310" fill="none" stroke="#10B981" stroke-width="16" stroke-linecap="round"/>
        """,
    )


def approval_shield() -> str:
    return logo_svg(
        "Approval Shield",
        "A shield containing an envelope and a check mark represents trusted senders and approval gates.",
        "#EFF6FF",
        """
        <path d="M256 82L388 134V244C388 340 330 398 256 430C182 398 124 340 124 244V134Z" fill="#1D4ED8"/>
        <path d="M256 104L364 146V242C364 322 316 372 256 402C196 372 148 322 148 242V146Z" fill="#2563EB"/>
        <rect x="184" y="154" width="144" height="108" rx="16" fill="none" stroke="#FFFFFF" stroke-width="12"/>
        <path d="M196 170L256 214L316 170" fill="none" stroke="#FFFFFF" stroke-width="12" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M190 306L236 352L326 262" fill="none" stroke="#4ADE80" stroke-width="22" stroke-linecap="round" stroke-linejoin="round"/>
        """,
    )


def at_command() -> str:
    return logo_svg(
        "At Command",
        "An at-sign built from vector shapes contains a terminal prompt, combining an email address with a computer command.",
        "#111827",
        """
        <circle cx="256" cy="256" r="184" fill="#1E3A8A"/>
        <circle cx="232" cy="252" r="116" fill="none" stroke="#F8FAFC" stroke-width="32"/>
        <path d="M348 164V306Q348 356 298 356H272" fill="none" stroke="#F8FAFC" stroke-width="32" stroke-linecap="round"/>
        <path d="M194 230L236 254L194 278" fill="none" stroke="#34D399" stroke-width="16" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M246 278H272" fill="none" stroke="#34D399" stroke-width="16" stroke-linecap="round"/>
        """,
    )


def e_in_c() -> str:
    return logo_svg(
        "E in a Two-way C",
        "An E sits inside a C-shaped orbit with two arrowheads, forming an abstract E2C monogram about two-way email control.",
        "#F8FAFC",
        """
        <path d="M356 142A160 160 0 1 0 356 370" fill="none" stroke="#2563EB" stroke-width="30" stroke-linecap="round"/>
        <path d="M356 142L316 136L342 176Z" fill="#10B981"/>
        <path d="M356 370L316 376L342 336Z" fill="#2563EB"/>
        <rect x="190" y="172" width="34" height="168" rx="8" fill="#0F172A"/>
        <rect x="190" y="172" width="112" height="34" rx="8" fill="#0F172A"/>
        <rect x="190" y="239" width="88" height="34" rx="8" fill="#0F172A"/>
        <rect x="190" y="306" width="112" height="34" rx="8" fill="#0F172A"/>
        """,
    )


def envelope_prompt() -> str:
    return logo_svg(
        "Envelope Prompt",
        "A clean envelope contains both an envelope flap and a terminal prompt, making the email-to-command connection direct.",
        "#2563EB",
        """
        <rect x="80" y="128" width="352" height="256" rx="36" fill="#F8FAFC"/>
        <path d="M104 152L256 264L408 152" fill="none" stroke="#1D4ED8" stroke-width="18" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M158 292L204 326L158 360" fill="none" stroke="#0F172A" stroke-width="18" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="M226 360H310" fill="none" stroke="#10B981" stroke-width="18" stroke-linecap="round"/>
        """,
    )


LOGOS = {
    "01-reply-loop.svg": reply_loop,
    "02-approval-shield.svg": approval_shield,
    "03-at-command.svg": at_command,
    "04-e-in-c.svg": e_in_c,
    "05-envelope-prompt.svg": envelope_prompt,
}

DESCRIPTIONS = {
    "01-reply-loop.svg": ("Reply Loop", "Two-way replies meet a local terminal."),
    "02-approval-shield.svg": ("Approval Shield", "Trusted senders and explicit approval."),
    "03-at-command.svg": ("At Command", "The email address becomes a command."),
    "04-e-in-c.svg": ("E in a Two-way C", "An abstract E2C monogram."),
    "05-envelope-prompt.svg": ("Envelope Prompt", "An envelope built around a prompt."),
}


def preview_html() -> str:
    cards = []
    for filename, (_, summary) in DESCRIPTIONS.items():
        title = DESCRIPTIONS[filename][0]
        cards.append(
            f"""      <article class="card">
        <img src="{filename}" alt="{escape(title)} logo" width="256" height="256">
        <div><h2>{escape(title)}</h2><p>{escape(summary)}</p><code>{filename}</code></div>
      </article>"""
        )
    return dedent(
        f"""\
        <!doctype html>
        <html lang="en">
        <head>
          <meta charset="utf-8">
          <meta name="viewport" content="width=device-width, initial-scale=1">
          <title>Email-to-Computer — Logo Explorations</title>
          <style>
            * {{ box-sizing: border-box; }}
            body {{ margin: 0; padding: 48px 24px; background: #e9eef5; color: #0f172a; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
            main {{ max-width: 1120px; margin: 0 auto; }}
            header {{ margin-bottom: 32px; }}
            h1 {{ margin: 0 0 8px; font-size: clamp(28px, 5vw, 44px); }}
            header p {{ margin: 0; color: #526079; }}
            .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 20px; }}
            .card {{ display: grid; grid-template-columns: 160px 1fr; align-items: center; gap: 20px; padding: 20px; background: white; border: 1px solid #d7dee9; border-radius: 24px; box-shadow: 0 12px 32px #1e3a8a12; }}
            img {{ display: block; width: 160px; height: 160px; }}
            h2 {{ margin: 0 0 8px; font-size: 20px; }}
            p {{ margin: 0 0 12px; color: #526079; line-height: 1.45; }}
            code {{ color: #1d4ed8; font-size: 12px; overflow-wrap: anywhere; }}
            @media (max-width: 520px) {{ .card {{ grid-template-columns: 1fr; }} img {{ margin: auto; }} }}
          </style>
        </head>
        <body>
          <main>
            <header><h1>Email-to-Computer</h1><p>Five code-generated logo directions · vector SVG · no external dependencies</p></header>
            <section class="grid" aria-label="Logo concepts">
        {chr(10).join(cards)}
            </section>
          </main>
        </body>
        </html>
        """
    )


def main() -> None:
    for filename, generator in LOGOS.items():
        (OUTPUT_DIR / filename).write_text(generator(), encoding="utf-8")
    (OUTPUT_DIR / "index.html").write_text(preview_html(), encoding="utf-8")
    print(f"Generated {len(LOGOS)} SVG logos and index.html in {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
