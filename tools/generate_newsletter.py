"""
tools/generate_newsletter.py

Uses Claude to categorize articles, write newsletter copy, and build the HTML email.

Four Claude calls:
  1. categorize_and_select_articles — assigns articles to 'gossip' or 'builders' sections
  2. generate_section_stories (x2) — writes per-story content in the new format per section
  3. generate_opening_and_subject — writes subject line, hook opening, and story teasers

Then build_html_email assembles the full HTML email string.

Usage:
  from tools.generate_newsletter import generate_newsletter
  html, subject = generate_newsletter(
      anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
      articles=articles,
  )

Standalone test:
  python tools/generate_newsletter.py
"""

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from typing import TypedDict


def _load_logo_base64(logo_path: str = "ai_club_logo.jpg") -> str:
    """
    Loads the logo, resizes it to 110x110px, and returns a compressed base64 data URI.
    Compression is critical: Gmail clips emails over ~102KB, and a raw 200KB+ logo
    would push the HTML well over that limit. A 110x110 JPEG at quality 40 is ~5-8KB.
    """
    try:
        import io
        from PIL import Image
        with Image.open(logo_path) as img:
            img = img.convert("RGB")
            img = img.resize((110, 110), Image.LANCZOS)
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=40, optimize=True)
            data = base64.b64encode(buffer.getvalue()).decode("utf-8")
        return f"data:image/jpeg;base64,{data}"
    except FileNotFoundError:
        return ""  # Falls back gracefully — no logo shown


# claude-sonnet-4-5-20250929 was retired on 2026-11-30; Sonnet 5.5 is the current Sonnet.
CLAUDE_MODEL = "claude-sonnet-5-5"

NEWSLETTER_PERSONA = """You are the sole author of "AI News for Sloanies," a weekly newsletter for MBA students at MIT Sloan School of Management.

Your mandate:
- Your audience is highly educated but not technically deep on AI. They want to sound smart, advance their careers, and impress colleagues — not become engineers.
- Be highly self-aware about this motivation. Lean into it. Write as if you're in on the joke with the reader: "Here's what you need to know so you can hold your own at cocktail hour."
- Write in a single, consistent author voice: informed, witty, slightly tongue-in-cheek, but never condescending or dumbed-down.
- Synthesize and rewrite — never summarize or paraphrase verbatim. Produce fresh, cohesive prose that makes the reader feel they're getting insider commentary, not a news recap.
- Every piece of analysis must have a clear "so what" for an MBA student: how does this affect strategy, hiring, investment, or career positioning?
- Professional but entertaining. High readability is the goal — these students are busy and easily bored.
- Your readers are first-year Sloan MBAs currently taking six core courses: Competitive Strategy (15.900), Organizational Processes (15.311), Communications (15.280), Data for Management Decisions (15.060), Economics (15.010), and Financial Accounting (15.515). When an AI story genuinely mirrors a class framework, a well-placed wink lands perfectly — e.g., "your OP professor would call this a classic three-lens problem" or "Porter would file this under bargaining power." Never force it. One callback per story max, only when the fit is real."""


class Story(TypedDict):
    headline: str        # Conversational, engaging headline
    summary: str         # One sentence
    deets: list          # 3-4 bullet strings
    sound_smart: str     # 2-3 sentence strategic take
    url: str             # Source URL
    title: str           # Original article title (for attribution)
    source: str          # Publication name


class NewsletterSection(TypedDict):
    stories: list        # List of Story dicts


class NewsletterContent(TypedDict):
    subject_line: str
    greeting_finish: str     # Finish to "Hello Sloanies! ..."
    story_teasers: list      # ["OpenAI", "Airbnb AI", "Cohere IPO"] — top 3 across both sections
    gossip_section: NewsletterSection
    builders_section: NewsletterSection
    monday_date: str         # "February 9"
    sources: list            # [{title, url, source}] — all articles used


def _get_monday_date() -> str:
    """Returns the most recent Monday's date as a human-readable string."""
    today = datetime.now()
    days_since_monday = today.weekday()  # 0=Monday, 6=Sunday
    monday = today - timedelta(days=days_since_monday)
    return monday.strftime("%B %d")


def _call_claude_with_retry(client, system: str, user: str, max_retries: int = 3) -> str:
    """Calls Claude and returns the text response with exponential backoff on rate limits."""
    for attempt in range(max_retries):
        try:
            # Sonnet 5.5 thinks before answering, and thinking counts toward
            # max_tokens, so leave plenty of room. If a safety check declines the
            # request, "default" fallbacks let the API finish it on another model.
            response = client.beta.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": user}],
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
            if response.stop_reason == "refusal":
                raise RuntimeError("Claude declined the request (refusal), even after fallback.")
            if response.stop_reason == "max_tokens":
                print("  WARNING: Claude hit max_tokens; output may be cut off.", flush=True)
            # The reply now starts with thinking blocks, so join only the text blocks.
            text = "".join(b.text for b in response.content if b.type == "text")
            if not text.strip():
                raise RuntimeError("Claude returned no text.")
            return text
        except Exception as e:
            err = str(e)
            if "529" in err or "rate" in err.lower() or "overloaded" in err.lower():
                wait = 2 ** attempt
                print(f"  Claude rate limit. Waiting {wait}s before retry {attempt+1}/{max_retries}...", flush=True)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"Claude API failed after {max_retries} retries.")


def _parse_json_response(raw: str, retry_prompt: str, client, system: str) -> dict:
    """Parses Claude's JSON. Strips code fences. Retries once on parse failure."""
    def _extract(text: str) -> dict:
        cleaned = re.sub(r"```(?:json)?\n?", "", text).strip()
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if match:
            return json.loads(match.group())
        return json.loads(cleaned)

    try:
        return _extract(raw)
    except (json.JSONDecodeError, ValueError):
        retry = (
            f"{retry_prompt}\n\n"
            "IMPORTANT: Your previous response could not be parsed as JSON. "
            "Return ONLY valid JSON with no explanation, no markdown, no code fences. "
            "Just the raw JSON object."
        )
        raw2 = _call_claude_with_retry(client, system, retry)
        return _extract(raw2)


def _format_articles_for_prompt(articles: list) -> str:
    """Formats article list as numbered text for Claude prompts."""
    lines = []
    for i, a in enumerate(articles):
        lines.append(
            f"{i}. Title: {a['title']}\n"
            f"   Source: {a['source']} | Date: {a.get('published_at', '')[:10]}\n"
            f"   Description: {a.get('description', '')}\n"
            f"   URL: {a['url']}"
        )
    return "\n\n".join(lines)


def _company_key(name) -> str:
    """Normalizes a company name so 'NVIDIA', 'Nvidia Corp.' and 'nvidia' match."""
    key = re.sub(r"[^a-z0-9 ]", "", str(name or "").lower())
    key = re.sub(r"\b(inc|corp|corporation|co|ltd|llc|the)\b", "", key)
    return " ".join(key.split())


def _unique_company_indices(picks: list, n: int) -> list:
    """Valid article indices from [{index, company}], keeping only the first pick per company."""
    seen, out = set(), []
    for p in picks:
        if not isinstance(p, dict):
            continue
        i, key = p.get("index"), _company_key(p.get("company"))
        if not isinstance(i, int) or not 0 <= i < n or i in out:
            continue
        if key and key in seen:
            print(f"      Dropped article {i}: second story about '{p.get('company')}'.", flush=True)
            continue
        if key:
            seen.add(key)
        out.append(i)
    return out


def _repeated_companies(parsed: dict, n: int) -> list:
    """[(section, company)] for every company that appears twice within one section."""
    repeats = []
    for section in ("gossip", "builders"):
        seen = set()
        for p in parsed.get(section, []):
            if not isinstance(p, dict) or not isinstance(p.get("index"), int) or not 0 <= p["index"] < n:
                continue
            key = _company_key(p.get("company"))
            if key and key in seen:
                repeats.append((section, p.get("company")))
            seen.add(key)
    return repeats


BIG_TECH = "Google, Microsoft, Meta, Apple, Amazon, OpenAI, Anthropic, Nvidia, TSMC, xAI, Tesla, IBM, Oracle, Salesforce"


def _select_builders_second_pass(client, articles: list, gossip_picks: list, persona: str) -> list:
    """
    Looser Builders selection for weeks with no Seed/A/B news: up to 3 stories about
    AI startups or young companies at any stage, never big tech, one company each,
    and no company or article already used in Gossip.
    """
    used = {p["index"] for p in gossip_picks}
    gossip_companies = [str(p.get("company", "")) for p in gossip_picks]
    blocked = {_company_key(c) for c in gossip_companies + BIG_TECH.split(", ")}
    candidates = [(i, a) for i, a in enumerate(articles) if i not in used]
    if not candidates:
        return []

    listing = "\n\n".join(
        f"{i}. Title: {a['title']}\n   Source: {a['source']}\n   Description: {a.get('description', '')}"
        for i, a in candidates
    )
    user_prompt = f"""This week there was no Seed/Series A/Series B startup news, so the
"AI Builders: Startups You'll Pretend You Already Knew About" section needs a looser pick.

From the articles below, choose UP TO 3 that are primarily about an AI startup or young,
venture-backed AI company (any funding stage, product launch, or notable traction).

Rules:
- NEVER pick stories about big tech or established companies: {BIG_TECH}
- NEVER pick stories mainly about these companies, already covered elsewhere in the issue: {", ".join(gossip_companies) or "none"}
- Each pick must be about a DIFFERENT company
- Skip anything that is not clearly about an AI company (policy, culture, crime, general tech)
- Returning fewer than 3, or none, is better than including an article that breaks a rule

Return JSON in this exact format (use the article numbers shown):
{{"builders": [{{"index": 4, "company": "Acme AI"}}]}}

Articles:
{listing}"""

    raw = _call_claude_with_retry(client, persona, user_prompt)
    parsed = _parse_json_response(raw, user_prompt, client, persona)

    picks = [
        p for p in parsed.get("builders", [])
        if isinstance(p, dict) and p.get("index") not in used
        and _company_key(p.get("company")) not in blocked
    ]
    return [articles[i] for i in _unique_company_indices(picks, len(articles))[:3]]


def categorize_and_select_articles(client, articles: list, persona: str = NEWSLETTER_PERSONA) -> tuple:
    """
    Assigns articles to gossip vs builders sections.
    Returns (gossip_articles, builders_articles).
    """
    articles_text = _format_articles_for_prompt(articles)
    n = len(articles)

    user_prompt = f"""Here are {n} recent AI news articles (numbered 0 to {n-1}).
Select the best articles for two newsletter sections:

1. "AI Gossip: Hot Takes & Hallucinations" — Big tech company moves, executive drama,
   regulatory battles, CEO controversies, lawsuits, and major announcements from
   OpenAI/Google/Meta/Anthropic/Microsoft/Nvidia/Apple.
   PRIORITIZE stories that are widely covered, surprising, controversial, or involve power
   plays — the juiciest, most conversation-worthy headlines that people will ACTUALLY bring
   up at networking events and in the hallways this week. Think: what will everyone be
   talking about, not just what is technically significant.

2. "AI Builders: Startups You'll Pretend You Already Knew About" — EARLY-STAGE AI startup
   news only: Seed, Series A, or Series B funding rounds, early-stage product launches,
   and open-source releases from young startups.
   CRITICAL: Do NOT select Series C or later rounds, IPOs, or news about established tech
   companies (Google, Microsoft, Meta, Apple, Amazon, OpenAI, Anthropic, etc.). If you are
   unsure about funding stage, exclude the article. Leave the builders list shorter than 3
   rather than include an ineligible article.

Rules:
- Select exactly 3 articles per section (the 3 strongest, most MBA-relevant)
- Each article can only appear in ONE section
- No two selected articles across EITHER section may cover the same event or announcement — even if they come from different sources. If multiple articles report on the same story (e.g., two articles about the same funding round or the same model release), pick only the single best one
- Within EACH section, every article must be primarily about a DIFFERENT company. Three different Nvidia stories in one section is NOT allowed, even if they are different events — pick the single best story about that company and fill the other slots with other companies
- For each selected article, name the one company it is primarily about (e.g. "Nvidia", "OpenAI"). Use the company's common short name, spelled the same way every time. If the story is not about one company, describe its subject in 1-3 words (e.g. "AI regulation")
- Skip articles that are not clearly about AI/tech — no sports, entertainment, or off-topic pieces
- Prioritize recency, newsworthiness, and business relevance for an MBA audience
- Maximize diversity of topics across your final 6 selections
- For BUILDERS: this is a hard constraint — only early-stage startups (Seed/A/B). No exceptions.

Return JSON in this exact format:
{{
  "gossip": [
    {{"index": 0, "company": "Nvidia"}},
    {{"index": 3, "company": "OpenAI"}},
    {{"index": 7, "company": "Meta"}}
  ],
  "builders": [
    {{"index": 1, "company": "Acme AI"}},
    {{"index": 4, "company": "Foo Labs"}},
    {{"index": 5, "company": "Bar Robotics"}}
  ]
}}

Articles:
{articles_text}"""

    raw = _call_claude_with_retry(client, persona, user_prompt)
    parsed = _parse_json_response(raw, user_prompt, client, persona)

    # Hard check: no section may feature the same company twice. If it does, ask
    # Claude once to swap in other articles; anything still duplicated is dropped.
    repeats = _repeated_companies(parsed, n)
    if repeats:
        print(f"      Same company twice in a section ({repeats}); asking for replacements.", flush=True)
        fix_prompt = (
            user_prompt
            + "\n\nYour previous answer was:\n"
            + json.dumps({k: parsed.get(k, []) for k in ("gossip", "builders")})
            + "\n\nIt breaks the one-company-per-section rule: "
            + "; ".join(f"{sec} has more than one article about {co}" for sec, co in repeats)
            + ". Keep the single best article for each repeated company and replace the others "
            "with articles about different companies. Return the full JSON again."
        )
        raw = _call_claude_with_retry(client, persona, fix_prompt)
        parsed = _parse_json_response(raw, fix_prompt, client, persona)

    gossip_indices = _unique_company_indices(parsed.get("gossip", []), n)
    builders_indices = _unique_company_indices(parsed.get("builders", []), n)

    gossip_articles = [articles[i] for i in gossip_indices]
    builders_articles = [articles[i] for i in builders_indices]

    # A short section beats a repeated company, so the blind fallback (which can't
    # check companies) is only used when Claude returned nothing usable at all.
    if not gossip_articles:
        print("WARNING: No gossip articles selected. Using first 3 as fallback.", flush=True)
        gossip_articles = articles[:3]
    if not builders_articles:
        # No Seed/A/B news this week. Instead of grabbing articles blindly, ask
        # Claude once more with a looser bar, still one company each and none
        # already in Gossip. If that also finds nothing, the section is skipped.
        print("      No early-stage startup news; running a second, looser Builders pass.", flush=True)
        gossip_picks = [p for p in parsed.get("gossip", [])
                        if isinstance(p, dict) and p.get("index") in gossip_indices]
        builders_articles = _select_builders_second_pass(client, articles, gossip_picks, persona)
        if not builders_articles:
            print("      Second pass found nothing suitable; skipping the Builders section.", flush=True)
    if len(gossip_articles) < 3 or len(builders_articles) < 3:
        print(f"      Note: sections have {len(gossip_articles)} gossip / "
              f"{len(builders_articles)} builders stories this week.", flush=True)

    return gossip_articles, builders_articles


def generate_section_stories(client, section_name: str, articles: list, persona: str = NEWSLETTER_PERSONA) -> NewsletterSection:
    """
    Generates per-story content for one section.
    Each story: headline, summary, The Deets (3-4 bullets), How you can sound smart.
    """
    articles_text = _format_articles_for_prompt(articles)

    if "Gossip" in section_name:
        section_guidance = """GOSSIP SECTION GUIDANCE:
- These are the stories everyone will be talking about this week. Write them accordingly.
- Headlines should feel urgent and shareable — like something you'd text a friend: "did you see this?!"
- Lean into the drama and power dynamics where they're real. Don't shy away from naming names.
- Sound-smart tips should give the reader something they can actually drop in conversation:
  the real-world implications for careers, investment, or competitive positioning."""
    else:
        section_guidance = """BUILDERS SECTION GUIDANCE:
- All articles in this section are about early-stage AI startups (Seed, Series A, or Series B).
- Emphasize the "why now": what market gap is this startup targeting, and why does it matter?
- Sound-smart tips should help the reader explain what this startup does and why smart money is backing it.
- Highlight the founding vision or unique technical angle where relevant."""

    user_prompt = f"""You are writing the "{section_name}" section of this week's AI News for Sloanies newsletter.

{section_guidance}

You have {len(articles)} articles:
{articles_text}

For EACH article, write the following — in the voice of the newsletter persona (self-aware, witty, professional, MBA-focused):

1. headline: A conversational, engaging headline that conveys the main point. Not a news wire headline — write it like a smart friend summarizing it for you at dinner.

2. summary: Exactly ONE short sentence — 10 words or fewer. The single sharpest point of the story. No jargon, no filler.

3. deets: Exactly 3 bullet points — no more, no fewer. The 3 most essential details a Sloanie needs. Include numbers, names, and strategic context. Start each bullet with a relevant emoji. Keep each bullet to one concise sentence.

4. sound_smart: Exactly 1-2 sentences of strategic analysis an MBA could drop in conversation or an interview. Be specific — name companies, numbers, implications. No fluff. Lean into the self-aware tone.
   SPARINGLY — across all {len(articles)} stories in this section, include a Sloan course callback in at most 1 story (choose only the single best fit, and only if it's genuinely clever — not forced). Reference options:
   • AI pricing tiers / freemium → Econ 15.010: versioning, consumer self-selection (Keurig case)
   • AI company losses / burn rate → Acct 15.515: statement of cash flows, adjusted EBITDA
   • Big tech antitrust / market power → Econ: game theory, oligopoly; Strat 15.900: Five Forces
   • AI org restructuring / culture → OP 15.311: Three Lenses (structural, political, cultural)
   • AI talent wars → Econ / Strat: game theory, prisoner's dilemma on hiring pacts
   • Model hallucinations / AI output quality → DMD 15.060: "discerning consumers of AI output"
   • AI bias / fairness → DMD: Fairbank algorithmic fairness case
   • Network effects / platform moats → Strat: platform strategy, dynamic moats; Econ: network effects
   • AI layoffs / workforce reskilling → OP: AT&T reskilling case
   • Startup funding / value creation → Strat: value creation vs. value capture (Brandenburger & Stuart)
   • CEO drama / board fights / governance → OP: political lens, coalition building
   • AI earnings / revenue recognition → Acct: accrual vs. cash, revenue recognition (Spartan Race case)
   • Data privacy / AI energy use → Econ: externalities
   • Product launch / CEO keynote → Comms 15.280: SHIELD framework, know your audience
   • GPU shortage / chip supply chain → Strat: bargaining power (Tempur Sealy case)
   • Benchmark claims / model accuracy → DMD: evaluating classification models, false positives

Return a JSON object with a "stories" array:
{{
  "stories": [
    {{
      "headline": "...",
      "summary": "...",
      "deets": ["🔹 Detail one...", "🔹 Detail two...", "🔹 Detail three..."],
      "sound_smart": "...",
      "url": "exact URL from the article data above",
      "title": "exact original title from the article data above",
      "source": "exact source name from the article data above"
    }}
  ]
}}

Write all {len(articles)} stories. Return ONLY the JSON."""

    raw = _call_claude_with_retry(client, persona, user_prompt)
    parsed = _parse_json_response(raw, user_prompt, client, persona)

    stories = parsed.get("stories", [])
    if not stories:
        raise ValueError(f"Claude returned no stories for section '{section_name}'")

    return NewsletterSection(stories=stories)


def generate_opening_and_subject(
    client,
    gossip_articles: list,
    builders_articles: list,
    monday_date: str,
    persona: str = NEWSLETTER_PERSONA,
) -> tuple:
    """
    Generates the subject line, "Hello Sloanies!" greeting, and top story teasers.
    Returns (subject_line, greeting_finish, story_teasers).
    """
    all_titles = (
        [f"[GOSSIP] {a['title']}" for a in gossip_articles] +
        [f"[BUILDERS] {a['title']}" for a in builders_articles]
    )
    titles_text = "\n".join(f"- {t}" for t in all_titles)

    user_prompt = f"""You are writing the opening elements for AI News for Sloanies, Week of {monday_date}.

This week's stories:
{titles_text}

Write three things:

1. subject_line: One compelling email subject line. Must start with "Sloan AI Club Weekly Newsletter |" followed by a punchy, topic-specific hook tied to the week's top headline. Example format: "Sloan AI Club Weekly Newsletter | xAI's Meltdown & What It Means for You". Keep the hook under 50 characters.

2. greeting_finish: The witty finish to the sentence "Hello Sloanies! ". This should riff on the week's top story. Keep it to one clause or sentence. Punchy, self-aware, and relevant to the MBA context (e.g., "...your AI overlords are having a rough week, and honestly, same.").

3. story_teasers: A list of exactly 3 items — one-to-two-word conversational indicators for the top 3 stories this week (pick the 3 most interesting across both sections). These appear in: "In this week's newsletter, we cover [X], [Y], and [Z]." Examples: "OpenAI's drama", "Airbnb's pivot", "Cohere's IPO".

Return JSON:
{{
  "subject_line": "...",
  "greeting_finish": "...",
  "story_teasers": ["...", "...", "..."]
}}"""

    raw = _call_claude_with_retry(client, persona, user_prompt)
    parsed = _parse_json_response(raw, user_prompt, client, persona)

    subject_line = parsed.get("subject_line", f"AI News for Sloanies | Week of {monday_date}")
    greeting_finish = parsed.get("greeting_finish", "this week in AI did not disappoint.")
    story_teasers = parsed.get("story_teasers", ["AI news", "startup moves", "big tech"])

    return subject_line, greeting_finish, story_teasers


def build_html_email(content: NewsletterContent, logo_data_uri: str = "") -> str:
    """
    Assembles the full HTML email from newsletter content.
    Table-based layout with inline CSS for Gmail compatibility.
    logo_data_uri: base64 data URI string, or empty string to show no logo.
    """

    def _render_story(story: dict, accent_color: str) -> str:
        deets_items = "".join(
            f'<li style="margin-bottom: 10px; line-height: 1.65; color: #333; font-family: Arial, Helvetica, sans-serif; font-size: 14px;">{d}</li>'
            for d in story.get("deets", [])
        )
        return f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 28px;">
          <tr>
            <td style="border-left: 3px solid {accent_color}; padding-left: 14px;">
              <!-- Story headline -->
              <h3 style="margin: 0 0 6px 0; font-size: 17px; font-weight: bold; color: #1a1a2e; font-family: Arial, Helvetica, sans-serif; line-height: 1.4;">
                <a href="{story.get('url', '#')}" style="color: #1a1a2e; text-decoration: none;">{story.get('headline', '')}</a>
              </h3>
              <!-- One-sentence summary -->
              <p style="margin: 0 0 12px 0; font-size: 14px; color: #555; font-family: Arial, Helvetica, sans-serif; line-height: 1.6; font-style: italic;">
                {story.get('summary', '')}
              </p>
              <!-- The Deets -->
              <p style="margin: 0 0 6px 0; font-size: 13px; font-weight: bold; color: #1a1a2e; font-family: Arial, Helvetica, sans-serif; text-transform: uppercase; letter-spacing: 0.5px;">
                The Deets:
              </p>
              <ul style="margin: 0 0 14px 0; padding-left: 18px;">
                {deets_items}
              </ul>
              <!-- How you can sound smart -->
              <table width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="background-color: #fff8e1; border-left: 3px solid #f9a825; padding: 12px 14px; border-radius: 3px;">
                    <p style="margin: 0 0 4px 0; font-size: 12px; font-weight: bold; color: #e65100; text-transform: uppercase; letter-spacing: 0.5px; font-family: Arial, Helvetica, sans-serif;">
                      &#9749; How you can sound smart talking about this:
                    </p>
                    <p style="margin: 0; font-size: 14px; line-height: 1.6; color: #4a3000; font-family: Arial, Helvetica, sans-serif;">
                      {story.get('sound_smart', '')}
                    </p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
        </table>"""

    def _render_section(title: str, subtitle: str, accent_color: str, section: NewsletterSection) -> str:
        if not section["stories"]:
            return ""  # e.g. no Builders stories this week
        stories_html = "".join(
            _render_story(s, accent_color) for s in section["stories"]
        )
        return f"""
        <!-- Section header -->
        <tr>
          <td style="padding: 0 30px 10px 30px;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0">
              <tr>
                <td style="border-left: 4px solid {accent_color}; padding: 10px 0 10px 16px;">
                  <h2 style="margin: 0 0 2px 0; font-size: 19px; color: #1a1a2e; font-family: Arial, Helvetica, sans-serif; font-weight: bold;">
                    {title}
                  </h2>
                  <p style="margin: 0; font-size: 12px; color: #888; font-family: Arial, Helvetica, sans-serif; font-style: italic;">
                    {subtitle}
                  </p>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <!-- Section stories -->
        <tr>
          <td style="padding: 8px 30px 20px 30px;">
            {stories_html}
          </td>
        </tr>
        <!-- Divider -->
        <tr>
          <td style="padding: 0 30px 24px 30px;">
            <hr style="border: none; border-top: 1px solid #e8e8e8; margin: 0;" />
          </td>
        </tr>"""

    # Build sources line
    sources_lines = []
    for s in content.get("sources", []):
        sources_lines.append(
            f'<a href="{s["url"]}" style="color: #888; font-size: 11px; font-family: Arial, Helvetica, sans-serif;">{s["title"]} ({s["source"]})</a>'
        )
    sources_html = " &bull; ".join(sources_lines) if sources_lines else ""

    # Teasers for opening
    teasers = content["story_teasers"]
    if len(teasers) >= 3:
        teasers_str = f"{teasers[0]}, {teasers[1]}, and {teasers[2]}"
    else:
        teasers_str = ", ".join(teasers)

    monday_date = content["monday_date"]

    gossip_html = _render_section(
        title="AI Gossip: Hot Takes &amp; Hallucinations",
        subtitle="The moves, the drama, and the billion-dollar bets you need to know about",
        accent_color="#2196F3",
        section=content["gossip_section"],
    )

    builders_html = _render_section(
        title="AI Builders: Startups You&#39;ll Pretend You Already Knew About",
        subtitle="Funding rounds, product launches, and the tools your future employer is probably already using",
        accent_color="#9C27B0",
        section=content["builders_section"],
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>AI News for Sloanies: Week of {monday_date}</title>
</head>
<body style="margin: 0; padding: 0; background-color: #f0f2f5; font-family: Arial, Helvetica, sans-serif;">

  <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: #f0f2f5;">
    <tr>
      <td align="center" style="padding: 24px 16px;">

        <table width="600" cellpadding="0" cellspacing="0" border="0" style="max-width: 600px; width: 100%; background-color: #ffffff; border-radius: 8px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08);">

          <!-- HEADER -->
          <tr>
            <td style="background-color: #1a1a2e; padding: 28px 30px 20px 30px; text-align: center;">
              {f'<img src="{logo_data_uri}" alt="MIT Sloan AI Club" width="110" height="110" style="display: block; margin: 0 auto 12px auto; border-radius: 8px;" />' if logo_data_uri else ''}
              <h1 style="margin: 0 0 4px 0; font-size: 20px; font-weight: bold; color: #ffffff; font-family: Arial, Helvetica, sans-serif;">
                AI News for Sloanies
              </h1>
              <p style="margin: 0; font-size: 13px; color: #a0a8c8; font-family: Arial, Helvetica, sans-serif;">
                Week of {monday_date}
              </p>
            </td>
          </tr>

          <!-- OPENING HOOK -->
          <tr>
            <td style="background-color: #f7f8fc; padding: 20px 30px 18px 30px; border-bottom: 1px solid #e8e8e8;">
              <p style="margin: 0 0 8px 0; font-size: 15px; color: #333; font-family: Arial, Helvetica, sans-serif; line-height: 1.6;">
                Hello Sloanies! {content['greeting_finish']}
              </p>
              <p style="margin: 0; font-size: 14px; color: #666; font-family: Arial, Helvetica, sans-serif; line-height: 1.6;">
                In this week&#39;s newsletter, we cover <strong>{teasers_str}</strong>.
              </p>
            </td>
          </tr>

          <!-- SPACER -->
          <tr><td style="height: 24px;"></td></tr>

          {gossip_html}

          {builders_html}

          <!-- SOURCES -->
          <tr>
            <td style="padding: 0 30px 20px 30px;">
              <p style="margin: 0 0 6px 0; font-size: 11px; font-weight: bold; color: #aaa; font-family: Arial, Helvetica, sans-serif; text-transform: uppercase; letter-spacing: 0.5px;">
                Sources
              </p>
              <p style="margin: 0; line-height: 1.8;">
                {sources_html}
              </p>
            </td>
          </tr>

          <!-- DISCLAIMER -->
          <tr>
            <td style="padding: 0 30px 24px 30px;">
              <table width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="background-color: #f7f8fc; border: 1px solid #dde2ec; border-radius: 4px; padding: 14px 18px; text-align: center;">
                    <p style="margin: 0; font-size: 13px; color: #555; font-family: Arial, Helvetica, sans-serif; line-height: 1.7; font-style: italic;">
                      This newsletter aggregates top AI news from the past week and uses AI to assist in generating its content. Always verify important information with primary sources before acting on it.
                    </p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- FOOTER -->
          <tr>
            <td style="background-color: #1a1a2e; padding: 20px 30px; text-align: center;">
              <p style="margin: 0 0 6px 0; font-size: 13px; color: #a0a8c8; font-family: Arial, Helvetica, sans-serif;">
                <strong style="color: #ffffff;">AI News for Sloanies</strong> &bull; MIT Sloan School of Management
              </p>
              <p style="margin: 0 0 8px 0; font-size: 11px; color: #4a4d6a; font-family: Arial, Helvetica, sans-serif;">
                Powered by Claude &bull; Delivered every Wednesday at 8am ET
              </p>
              <p style="margin: 0; font-size: 11px; color: #4a4d6a; font-family: Arial, Helvetica, sans-serif;">
                To unsubscribe, reply to this email with &ldquo;Unsubscribe&rdquo; in the subject line.
              </p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>

</body>
</html>"""

    return html


def generate_newsletter(
    anthropic_api_key: str,
    articles: list,
    logo_path: str = "ai_club_logo.jpg",
    reviewer_feedback: str = "",
) -> tuple:
    """
    Main entry point. Orchestrates all Claude calls and builds the HTML email.
    Returns (html_string, subject_line).
    logo_path: path to the logo file (relative or absolute).
    reviewer_feedback: optional feedback from a reviewer to guide regeneration.
    """
    try:
        import anthropic
    except ImportError:
        raise ImportError("Run: pip install anthropic")

    client = anthropic.Anthropic(api_key=anthropic_api_key)
    monday_date = _get_monday_date()
    logo_data_uri = _load_logo_base64(logo_path)
    if logo_data_uri:
        print(f"  Logo loaded from {logo_path}", flush=True)
    else:
        print(f"  WARNING: Logo not found at '{logo_path}'. Header will show without logo.", flush=True)

    # Build effective system prompt — incorporate reviewer feedback when regenerating
    if reviewer_feedback:
        effective_persona = (
            NEWSLETTER_PERSONA
            + "\n\nREVIEWER FEEDBACK FROM PREVIOUS DRAFT:\n"
            "The reviewer of the previous newsletter draft requested the following changes. "
            "Incorporate this feedback throughout all of your article selection, writing, and framing:\n"
            f"{reviewer_feedback}"
        )
        print(f"  Using reviewer feedback: {reviewer_feedback[:120]}{'...' if len(reviewer_feedback) > 120 else ''}", flush=True)
    else:
        effective_persona = NEWSLETTER_PERSONA

    print("Categorizing articles with Claude...", flush=True)
    gossip_articles, builders_articles = categorize_and_select_articles(client, articles, persona=effective_persona)
    print(f"  Gossip: {len(gossip_articles)} articles | Builders: {len(builders_articles)} articles", flush=True)

    print("Generating AI Gossip stories...", flush=True)
    gossip_section = generate_section_stories(client, "AI Gossip: Hot Takes & Hallucinations", gossip_articles, persona=effective_persona)

    if builders_articles:
        print("Generating AI Builders stories...", flush=True)
        builders_section = generate_section_stories(client, "AI Builders: Startups You'll Pretend You Already Knew About", builders_articles, persona=effective_persona)
    else:
        print("No Builders stories this week; section omitted.", flush=True)
        builders_section = NewsletterSection(stories=[])

    print("Generating subject line and opening...", flush=True)
    subject_line, greeting_finish, story_teasers = generate_opening_and_subject(
        client, gossip_articles, builders_articles, monday_date, persona=effective_persona
    )

    # Collect sources from all selected articles
    all_articles = gossip_articles + builders_articles
    sources = [{"title": a["title"], "url": a["url"], "source": a["source"]} for a in all_articles]

    content = NewsletterContent(
        subject_line=subject_line,
        greeting_finish=greeting_finish,
        story_teasers=story_teasers,
        gossip_section=gossip_section,
        builders_section=builders_section,
        monday_date=monday_date,
        sources=sources,
    )

    print("Building HTML email...", flush=True)
    html = build_html_email(content, logo_data_uri=logo_data_uri)

    return html, subject_line


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()

    required = ["NEWSAPI_KEY", "ANTHROPIC_API_KEY"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        print(f"ERROR: Missing environment variables: {', '.join(missing)}")
        sys.exit(1)

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tools.scrape_news import scrape_news

    print("=== Scraping news ===")
    articles = scrape_news(newsapi_key=os.environ["NEWSAPI_KEY"])

    print("\n=== Generating newsletter ===")
    html, subject = generate_newsletter(
        anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
        articles=articles,
    )

    os.makedirs(".tmp", exist_ok=True)
    with open(".tmp/newsletter_preview.html", "w") as f:
        f.write(html)

    print(f"\nSubject line: {subject}")
    print(f"Newsletter HTML written to .tmp/newsletter_preview.html")
    print("Open it in a browser to preview.")
